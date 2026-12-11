// The default request timeout of HttpClient and every client built on it.
//
// axios reads `timeout` in milliseconds. The default is 200 000 ms (200 s), the same 200 s the Python SDK uses; it was
// 200, so every request without an explicit timeout was aborted after 0.2 s. These tests check the value that reaches
// axios (the instance default and the config of each request), that an explicit timeout still wins, and that a
// loopback request answered after 0.6 s completes once instead of timing out.

/* eslint-disable @typescript-eslint/no-explicit-any */
import * as http from "node:http";

import { APIKeyAuth, HttpClient } from "../api/auth";
import { HttpMethod } from "../api/types";
import { DEFAULT_SETTINGS, DEFAULT_TIMEOUT, DEFAULT_TIMEOUT_MS } from "../utils/constants";

jest.setTimeout(30_000);

const TWO_HUNDRED_SECONDS_MS = 200_000;

const clients: HttpClient[] = [];
afterEach(async () => {
  while (clients.length) {
    await clients.pop()!.close();
  }
  jest.restoreAllMocks();
});

const PROXY_VARS = ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy"];
const savedProxyEnv: Record<string, string | undefined> = {};
beforeAll(() => {
  // The loopback test below must reach its listener directly.
  for (const name of PROXY_VARS) {
    savedProxyEnv[name] = process.env[name];
    delete process.env[name];
  }
});
afterAll(() => {
  for (const name of PROXY_VARS) {
    if (savedProxyEnv[name] === undefined) delete process.env[name];
    else process.env[name] = savedProxyEnv[name];
  }
});

type Make = (config?: Record<string, unknown>) => HttpClient;

const unkeyed: Make = (config = {}) => {
  const made = new HttpClient({ baseUrl: "https://api.futureagi.com", ...config } as any);
  clients.push(made);
  return made;
};

const keyed: Make = (config = {}) => {
  const made = new APIKeyAuth({
    fiApiKey: "synthetic-api-key",
    fiSecretKey: "synthetic-secret-key",
    baseUrl: "https://api.futureagi.com",
    ...config,
  } as any);
  clients.push(made);
  return made;
};

const MAKERS: Array<[string, Make]> = [
  ["HttpClient", unkeyed],
  ["APIKeyAuth", keyed],
];

/** The request config `client.request` hands to axios, with axios itself stubbed (nothing is sent). */
async function sentConfig(client: HttpClient, timeout?: number): Promise<any> {
  const send = jest
    .spyOn((client as any)._axiosInstance, "request")
    .mockResolvedValue({ status: 200, statusText: "OK", data: { ok: true }, headers: {}, config: {} } as any);
  await client.request({ method: HttpMethod.GET, url: "/health", ...(timeout === undefined ? {} : { timeout }) });
  expect(send).toHaveBeenCalledTimes(1);
  return send.mock.calls[0][0];
}

describe("default request timeout", () => {
  test("the exported default is 200 000 ms (200 s), not 200 ms", () => {
    expect(DEFAULT_TIMEOUT_MS).toBe(TWO_HUNDRED_SECONDS_MS);
    expect(DEFAULT_TIMEOUT).toBe(TWO_HUNDRED_SECONDS_MS);
    expect(DEFAULT_SETTINGS.TIMEOUT).toBe(TWO_HUNDRED_SECONDS_MS);
  });

  test.each(MAKERS)("%s without a timeout gives axios 200000 as the instance default and on each request", async (_name, make) => {
    const client = make();

    expect(client.defaultTimeout).toBe(TWO_HUNDRED_SECONDS_MS);
    expect((client as any)._axiosInstance.defaults.timeout).toBe(TWO_HUNDRED_SECONDS_MS);
    expect((await sentConfig(client)).timeout).toBe(TWO_HUNDRED_SECONDS_MS);
  });

  test.each(MAKERS)("%s: a per-call timeout wins over the default", async (_name, make) => {
    const client = make();

    expect((await sentConfig(client, 1_234)).timeout).toBe(1_234);
  });

  test.each(MAKERS)("%s: a client timeout replaces the default, and a per-call timeout still wins", async (_name, make) => {
    const client = make({ timeout: 5_000 });

    expect(client.defaultTimeout).toBe(5_000);
    expect((client as any)._axiosInstance.defaults.timeout).toBe(5_000);
    expect((await sentConfig(client)).timeout).toBe(5_000);
    jest.restoreAllMocks();
    expect((await sentConfig(client, 750)).timeout).toBe(750);
  });

  test("a request answered after 0.6 s completes once with the default timeout", async () => {
    let received = 0;
    const server = http.createServer((_request, response) => {
      received++;
      setTimeout(() => {
        response.writeHead(200, { "Content-Type": "application/json" });
        response.end(JSON.stringify({ ok: true }));
      }, 600);
    });
    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    try {
      const { port } = server.address() as import("node:net").AddressInfo;
      const client = unkeyed({ baseUrl: `http://127.0.0.1:${port}` });

      const response: any = await client.request({ method: HttpMethod.GET, url: "/slow" });

      expect(response.status).toBe(200);
      expect(response.data).toEqual({ ok: true });
      // Sent once: no timeout, so nothing was sent again.
      expect(received).toBe(1);
    } finally {
      // Drop kept-alive sockets so close() does not wait for their idle timeout.
      (server as any).closeAllConnections?.();
      await new Promise<void>((resolve) => server.close(() => resolve()));
    }
  });
});
