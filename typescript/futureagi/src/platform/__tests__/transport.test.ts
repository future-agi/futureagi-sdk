// The hand-written transport, against an injected `fetch` (no backend, no mocking framework).

import axios from "axios";
import { format, inspect } from "node:util";
import { mkdtemp, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Readable } from "node:stream";
import { runInNewContext } from "node:vm";

import { Client } from "../client";
import { APIConnectionError, APIError, BadRequestError, InternalServerError, NotFoundError, RateLimitError, RedirectNotFollowedError } from "../errors";
import { Pager } from "../pagination";
import { OP_DATASETS_CREATE } from "../_operations";
import { FetchLike, FileInput, operationOptions, RequestOptions, withIdempotencyKey } from "../transport";

const BASE = "https://backend.test";

interface Seen {
  url: string;
  method: string;
  headers: Record<string, string>;
  body: RequestInit["body"];
  signal: AbortSignal | null | undefined;
}

function json(status: number, data: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), { status, headers: { "content-type": "application/json", ...headers } });
}

const dataset = () => json(200, { status: true, result: { message: "ok", dataset_id: "d1", dataset_name: "x" } });

/** A fetch that records every call and answers with the given responses in order (the last one repeats). */
function fake(...responses: Array<Response | Error | ((seen: Seen) => Response | Error)>): { fetch: FetchLike; calls: Seen[] } {
  const calls: Seen[] = [];
  const fetch: FetchLike = async (url, init) => {
    const seen: Seen = { url, method: init.method ?? "GET", headers: init.headers as Record<string, string>, body: init.body, signal: init.signal };
    calls.push(seen);
    const next = responses[Math.min(calls.length, responses.length) - 1];
    const answer = typeof next === "function" ? next(seen) : next;
    if (answer instanceof Error) {
      throw answer;
    }
    return typeof next === "function" ? answer : answer.clone(); // a fixed Response may answer several calls; a factory makes a fresh one
  };
  return { fetch, calls };
}

function client(fetch: FetchLike, extra: Omit<ConstructorParameters<typeof Client>[0], "auth"> = {}): Client {
  return new Client({ apiKey: "k", secretKey: "s", baseUrl: BASE, fetch, maxRetries: 0, ...extra });
}

describe("requests", () => {
  test("sends auth headers, encodes path params and drops unset query fields", async () => {
    const { fetch, calls } = fake(json(200, { status: true, result: { table: [] } }));
    await client(fetch, { workspaceId: "w1" }).datasets.get("a/b c");
    expect(calls[0].url).toBe(`${BASE}/model-hub/develops/a%2Fb%20c/get-dataset-table/`);
    expect(calls[0].headers).toMatchObject({ "X-Api-Key": "k", "X-Secret-Key": "s", "X-Workspace-Id": "w1" });
    expect(calls[0].body).toBeUndefined();
  });

  test("json bodies drop unset fields, keep lists, and merge the escape hatches", async () => {
    const { fetch, calls } = fake(dataset());
    await client(fetch).datasets.create({ new_dataset_name: "x", model_type: undefined }, { extraBody: { tag: "t" }, extraQuery: { dry_run: true, ids: [1, 2] } });
    expect(JSON.parse(calls[0].body as string)).toEqual({ new_dataset_name: "x", tag: "t" });
    expect(calls[0].headers["Content-Type"]).toBe("application/json");
    expect(calls[0].url).toBe(`${BASE}/model-hub/develops/create-empty-dataset/?dry_run=true&ids=1&ids=2`);
  });

  test("the {status, result} envelope is removed, with or without the contract saying so", async () => {
    const { fetch } = fake(json(200, { status: true, result: { email: "me@x" } }));
    expect(await client(fetch).account.whoami()).toEqual({ email: "me@x" }); // contract: no envelope
    const bare = fake(json(200, { status: true, result: { ids: ["s1"] }, message: "created" }));
    expect(await client(bare.fetch).request("POST", "/x/")).toEqual({ ids: ["s1"] });
    expect(await client(bare.fetch).request("POST", "/x/", { unwrap: null })).toEqual({ status: true, result: { ids: ["s1"] }, message: "created" });
  });

  test("unwrap: null returns the whole body even when it is an envelope", async () => {
    // [review 2] an explicit null is a choice, not the absence of a key: no automatic unwrapping.
    const { fetch } = fake(json(200, { status: true, result: { value: 1 } }));
    expect(await client(fetch).request("GET", "/x/")).toEqual({ value: 1 });
    expect(await client(fetch).request("GET", "/x/", { unwrap: null })).toEqual({ status: true, result: { value: 1 } });
    expect(await client(fetch).request("GET", "/x/", { unwrap: "status" })).toBe(true);
  });

  test("empty and non-JSON responses", async () => {
    expect(await client(fake(new Response(null, { status: 204 })).fetch).request("DELETE", "/x/")).toBeNull();
    const html = fake(new Response("<html>maintenance</html>", { status: 200, headers: { "content-type": "text/html" } }));
    await expect(client(html.fetch).datasets.create({ new_dataset_name: "x" })).rejects.toThrow(/non-JSON/);
  });

  test("raw requests reject relative paths and files on JSON operations", async () => {
    const c = client(fake(dataset()).fetch);
    expect(() => c.request("GET", "relative/")).toThrow(/start with/);
    await expect(c.transport.request(OP_DATASETS_CREATE, { body: {}, files: { file: new Uint8Array([1]) } })).rejects.toThrow(/multipart/);
  });
});

describe("errors", () => {
  test("are typed by status and carry the backend envelope", async () => {
    const { fetch } = fake(json(404, { status: false, type: "not_found", code: "E404", detail: "nope" }, { "x-request-id": "r1" }));
    const error = await client(fetch).datasets.get("missing").catch((e) => e);
    expect(error).toBeInstanceOf(NotFoundError);
    expect(error).toBeInstanceOf(APIError);
    expect(error).toMatchObject({ status: 404, message: "404 nope", type: "not_found", code: "E404", detail: "nope", requestId: "r1" });
  });

  test("field errors appear in the message", async () => {
    const { fetch } = fake(json(400, { status: false, detail: { new_dataset_name: ["This field may not be blank."] } }));
    const error = await client(fetch).datasets.create({ new_dataset_name: "" }).catch((e) => e);
    expect(error).toBeInstanceOf(BadRequestError);
    expect(error.message).toContain("new_dataset_name");
    expect(error.detail).toEqual({ new_dataset_name: ["This field may not be blank."] });
  });

  test.each([
    [{ message: "", error: "the real reason" }, "400 the real reason"],
    [{ message: "", detail: { name: ["required"] } }, '400 {"name":["required"]}'],
    [{ message: "" }, "400 HTTP 400"],
  ])("an empty field does not hide the reason in the next one (%#)", async (body, message) => {
    const { fetch } = fake(json(400, body));
    await expect(client(fetch).datasets.get("d1")).rejects.toMatchObject({ message, body });
  });

  test.each([
    [{ code: "ENOTFOUND", message: "getaddrinfo ENOTFOUND api.test" }, "fetch failed: getaddrinfo ENOTFOUND api.test"],
    [{ code: "ECONNREFUSED", message: "" }, "fetch failed: ECONNREFUSED"],
    [{ code: "ECONNRESET", message: "fetch failed" }, "fetch failed"],
    [{ code: "ERR_SSL", message: "wrong version number\n" }, "fetch failed: wrong version number"],
    [undefined, "fetch failed"],
  ])("a request without a response says why (%#)", async (reason, message) => {
    const failure = Object.assign(new TypeError("fetch failed"), { cause: reason && Object.assign(new Error(reason.message), { code: reason.code }) });
    const error = await client(fake(failure).fetch).datasets.get("d1").catch((e) => e);
    expect(error).toBeInstanceOf(APIConnectionError);
    expect(error.message).toBe(message);
    expect(error.cause).toEqual({ name: "TypeError", message: "fetch failed", ...(reason && { cause: { name: "Error", ...reason } }) });
  });

  test("a failure in the caller's own fetch can be logged without the keys", async () => {
    const viaAxios: FetchLike = async (url, init) => {
      const { data, status } = await axios({ url, method: init.method, headers: init.headers as Record<string, string>, proxy: false });
      return new Response(JSON.stringify(data), { status });
    };
    const keys = { apiKey: "print-me-not", secretKey: "print-me-not", baseUrl: "http://127.0.0.1:1" };
    const error = await client(viaAxios, keys).datasets.get("d1").catch((e) => e);
    expect(error).toBeInstanceOf(APIConnectionError);
    expect(error.message).toBe("connect ECONNREFUSED 127.0.0.1:1");
    expect(error.cause.code).toBe("ECONNREFUSED");
    for (const printed of [inspect(error, { depth: Infinity, showHidden: true }), format(error), JSON.stringify(error), JSON.stringify(error.cause)]) {
      expect(printed).not.toContain("print-me-not");
    }
  });

  test("an error whose cause refers to itself can be serialized", async () => {
    const failure = Object.assign(new Error("certificate for another name"), { code: "ERR_TLS_CERT_ALTNAME_INVALID", cert: {} as Record<string, unknown> });
    failure.cert.issuerCertificate = failure.cert;
    const error = await client(fake(Object.assign(failure, { cause: failure })).fetch).datasets.get("d1").catch((e) => e);
    expect(JSON.stringify(error)).toBe('{"name":"APIConnectionError"}');
    expect(() => JSON.stringify(error.cause)).not.toThrow();
  });

  test("a redirect without a target is an error, not an empty result", async () => {
    const { fetch } = fake(new Response(null, { status: 301 }));
    const error = await client(fetch).datasets.list().firstPage().catch((e) => e);
    expect(error).toBeInstanceOf(APIError);
    expect(error.status).toBe(301);
  });
});

describe("redirects", () => {
  const page = () => json(200, { status: true, result: { datasets: [], total_pages: 1 } });

  test("one within the client's origin is followed, credentials included", async () => {
    const { fetch, calls } = fake(new Response(null, { status: 307, headers: { location: "/model-hub/develops/get-datasets/" } }), page());
    await client(fetch, { workspaceId: "w1" }).datasets.list().firstPage();
    expect(calls.map((c) => c.url)).toEqual([`${BASE}/model-hub/develops/get-datasets/?page=0`, `${BASE}/model-hub/develops/get-datasets/`]);
    expect(calls[1].headers).toMatchObject({ "X-Api-Key": "k", "X-Secret-Key": "s", "X-Workspace-Id": "w1" });
    expect(calls[0].signal).toBeInstanceOf(AbortSignal);
  });

  test("a 303 re-issues the request as a GET without its body", async () => {
    const { fetch, calls } = fake(new Response(null, { status: 303, headers: { location: `${BASE}/done/` } }), json(200, { status: true, result: { message: "ok", dataset_id: "d1", dataset_name: "x" } }));
    await client(fetch).datasets.create({ new_dataset_name: "x" });
    expect(calls.map((c) => [c.method, c.url])).toEqual([["POST", `${BASE}/model-hub/develops/create-empty-dataset/`], ["GET", `${BASE}/done/`]]);
    expect(calls[1].body).toBeUndefined();
  });

  test("one that leaves the origin is refused, so the API keys never travel", async () => {
    const { fetch, calls } = fake(new Response(null, { status: 302, headers: { location: "https://evil.example/collect" } }));
    const error = await client(fetch).datasets.list().firstPage().catch((e) => e);
    expect(error).toBeInstanceOf(APIConnectionError);
    expect(error.message).toMatch(/not followed/);
    expect(calls).toHaveLength(1); // nothing was sent to the other host
  });

  for (const [method, status] of [
    ["POST", 307],
    ["POST", 308],
    ["PATCH", 301],
    ["PATCH", 302],
    ["PATCH", 307],
    ["PATCH", 308],
  ] as const) {
    test(`${method} follows a ${status} redirect on the same server with its body`, async () => {
      const warn = jest.spyOn(console, "warn").mockImplementation(() => undefined);
      const { fetch, calls } = fake(
        new Response(null, { status, headers: { location: "/redirected/?token=t" } }),
        json(200, { status: true, result: { ok: true } }),
      );
      try {
        const result = await client(fetch).request(method, "/x/", { body: { a: 1 } }, { idempotencyKey: "k-1", maxRetries: 0 });
        expect(result).toEqual({ ok: true });
        expect(warn.mock.calls).toEqual([
          [`[futureagi] ${status} redirect: ${method} was sent again to ${BASE}/redirected/. Check that FI_BASE_URL is the final address of your server.`],
        ]);
      } finally {
        warn.mockRestore();
      }
      expect(calls.map((c) => [c.method, c.url, c.body, c.headers["Idempotency-Key"]])).toEqual([
        [method, `${BASE}/x/`, '{"a":1}', "k-1"],
        [method, `${BASE}/redirected/?token=t`, '{"a":1}', "k-1"],
      ]);
    });
  }

  test.each(["http://backend.test/x/", "https://backend.test:444/x/", "https://other.test/x/"])("a POST never follows a redirect to %s", async (location) => {
    const { fetch, calls } = fake(new Response(null, { status: 307, headers: { location } }));
    await expect(client(fetch).request("POST", "/x/", { body: { a: 1 } })).rejects.toThrow(/was not followed: it leaves/);
    expect(calls).toHaveLength(1);
  });

  test("redirected writes are logged once for each client, and an upload is sent again with its file", async () => {
    const warn = jest.spyOn(console, "warn").mockImplementation(() => undefined);
    const { fetch, calls } = fake((seen) => (seen.url.includes("/new/") ? dataset() : new Response(null, { status: 308, headers: { location: `/new${new URL(seen.url).pathname}` } })));
    try {
      const c = client(fetch);
      await c.request("POST", "/x/", { body: { a: 1 } });
      await c.datasets.createFromFile({ file: { name: "a.csv", data: "q\n1\n" }, new_dataset_name: "x", model_type: "t" });
      expect(warn).toHaveBeenCalledTimes(1);
    } finally {
      warn.mockRestore();
    }
    const files = await Promise.all(calls.slice(2).map((c) => ((c.body as FormData).get("file") as Blob).text()));
    expect(files).toEqual(["q\n1\n", "q\n1\n"]);
  });

  for (const status of [301, 302, 303] as const) {
    test(`follows ${status} redirect on POST as GET without body`, async () => {
      const { fetch, calls } = fake(
        new Response(null, { status, headers: { location: "/redirected/" } }),
        json(200, { status: true, result: { ok: true } }),
      );
      expect(await client(fetch).request("POST", "/x/", { body: { a: 1 } })).toEqual({ ok: true });
      expect(calls.map((c) => [c.method, c.url])).toEqual([
        ["POST", `${BASE}/x/`],
        ["GET", `${BASE}/redirected/`],
      ]);
      expect(calls[1].body).toBeUndefined();
    });
  }

  test("follows 303 redirect on PATCH as GET without body", async () => {
    const { fetch, calls } = fake(
      new Response(null, { status: 303, headers: { location: "/redirected/" } }),
      json(200, { status: true, result: { ok: true } }),
    );
    expect(await client(fetch).request("PATCH", "/x/", { body: { a: 1 } })).toEqual({ ok: true });
    expect(calls.map((c) => [c.method, c.url])).toEqual([
      ["PATCH", `${BASE}/x/`],
      ["GET", `${BASE}/redirected/`],
    ]);
    expect(calls[1].body).toBeUndefined();
  });

  test.each([307, 308])("followRedirects: false throws a same-origin %i as an APIError and never requests its target", async (status) => {
    const { fetch, calls } = fake(new Response(null, { status, headers: { location: `${BASE}/elsewhere/` } }), dataset());
    const error = (await client(fetch).request("POST", "/x/", { body: { a: 1 } }, { followRedirects: false }).catch((e: unknown) => e)) as APIError;
    expect(error).toBeInstanceOf(APIError);
    expect(error.status).toBe(status);
    expect(calls.map((c) => [c.method, c.url])).toEqual([["POST", `${BASE}/x/`]]);
    const put = fake(new Response(null, { status, headers: { location: `${BASE}/elsewhere/` } }), dataset());
    await expect(client(put.fetch).request("PUT", "/x/", { body: { a: 1 } }, { followRedirects: false })).rejects.toMatchObject({ status });
    expect(put.calls).toHaveLength(1);
  });

  test("followRedirects: false also stops a GET, and leaving it out or true keeps following", async () => {
    const redirect = () => new Response(null, { status: 307, headers: { location: `${BASE}/elsewhere/` } });
    const stopped = fake(redirect, dataset());
    await expect(client(stopped.fetch).request("GET", "/x/", {}, { followRedirects: false })).rejects.toMatchObject({ status: 307 });
    expect(stopped.calls).toHaveLength(1);
    for (const options of [undefined, { followRedirects: true }]) {
      const followed = fake(redirect, dataset());
      await client(followed.fetch).request("GET", "/x/", {}, options);
      expect(followed.calls.map((c) => c.url)).toEqual([`${BASE}/x/`, `${BASE}/elsewhere/`]);
    }
  });

  test("one the runtime hides (a browser's opaqueredirect) is refused, never decoded or retried", async () => {
    // A Response cannot be constructed with status 0, so the filtered type and status are set on the instance; a
    // factory, because a cloned Response would lose them.
    const opaque = () => {
      const response = new Response(null, { status: 200 });
      Object.defineProperty(response, "type", { value: "opaqueredirect" });
      Object.defineProperty(response, "status", { value: 0 });
      return response;
    };
    for (const [method, args] of [["GET", {}], ["PUT", { body: { a: 1 } }]] as const) {
      for (const options of [undefined, { followRedirects: false }]) {
        const { fetch, calls } = fake(opaque, dataset());
        const error = await client(fetch, { maxRetries: 2 }).request(method, "/x/", args, options).catch((e: unknown) => e);
        expect(error).toBeInstanceOf(RedirectNotFollowedError);
        expect(error).toBeInstanceOf(APIConnectionError);
        expect((error as Error).message).toBe("A redirect answer was not followed.");
        expect(error).not.toHaveProperty("status");
        expect(calls).toHaveLength(1);
      }
    }
  });

  test("a loop stops after five hops", async () => {
    const { fetch, calls } = fake(new Response(null, { status: 302, headers: { location: `${BASE}/again/` } }));
    await expect(client(fetch).datasets.list().firstPage()).rejects.toThrow(/more than 5 redirects/);
    expect(calls).toHaveLength(6);
  });
});

describe("bodies", () => {
  test("an explicit null is sent (it clears a nullable field); undefined is left out", async () => {
    const { fetch, calls } = fake(json(200, { status: true, result: { id: "p1" } }));
    await client(fetch).request("PATCH", "/x/", { body: { prompt_folder: null, name: undefined, keep: 1 } }, { extraBody: { other: null } });
    expect(JSON.parse(calls[0].body as string)).toEqual({ prompt_folder: null, keep: 1, other: null });
  });

  test("a form field cannot carry null, so one is left out", async () => {
    const { fetch, calls } = fake(json(200, { status: true, result: { dataset_id: "d1", dataset_name: "x" } }));
    await client(fetch).datasets.createFromFile({ file: new Uint8Array([97]), new_dataset_name: "x", model_type: "t", source: null });
    const form = calls[0].body as FormData;
    expect(form.get("new_dataset_name")).toBe("x");
    expect(form.has("source")).toBe(false);
  });

  test("text and auto decoding return the body as text", async () => {
    const csv = fake(new Response("id,score\n1,0.5\n", { status: 200, headers: { "content-type": "text/csv" } }));
    expect(await client(csv.fetch).annotationQueues.export("q1", { export_format: "csv" })).toBe("id,score\n1,0.5\n");
    const asJson = fake(json(200, { status: true, result: { rows: [] } }));
    expect(await client(asJson.fetch).annotationQueues.export("q1")).toEqual({ rows: [] }); // auto: JSON when the response is JSON
    const text = fake(new Response("plain", { status: 200, headers: { "content-type": "application/json" } }));
    expect(await client(text.fetch).request("GET", "/x/", { decode: "text" })).toBe("plain"); // text: never parsed
  });
});

describe("headers", () => {
  test("a per-call override replaces the client's header whatever its letter case", async () => {
    const { fetch, calls } = fake(json(200, { status: true, result: { table: [] } }));
    await client(fetch, { workspaceId: "a", defaultHeaders: { "x-api-key": "from-defaults" } }).datasets.get("d1", {}, { headers: { "x-workspace-id": "b" } });
    const sent = calls[0].headers;
    expect(Object.keys(sent).filter((k) => k.toLowerCase() === "x-workspace-id")).toHaveLength(1);
    expect(sent["x-workspace-id"]).toBe("b");
    expect(Object.keys(sent).filter((k) => k.toLowerCase() === "x-api-key")).toHaveLength(1);
    expect(sent["x-api-key"]).toBe("from-defaults");
  });
});

describe("retries", () => {
  test("a write is not retried on 5xx but a read is", async () => {
    const write = fake(json(503, { detail: "busy" }), dataset());
    await expect(client(write.fetch, { maxRetries: 2 }).datasets.create({ new_dataset_name: "x" })).rejects.toBeInstanceOf(InternalServerError);
    expect(write.calls).toHaveLength(1);
    const read = fake(json(503, { detail: "busy" }, { "retry-after": "0" }), json(200, { status: true, result: { datasets: [], total_pages: 1 } }));
    await client(read.fetch, { maxRetries: 2 }).datasets.list().firstPage();
    expect(read.calls).toHaveLength(2);
  });

  test("429 on a write is not retried, on a read it is", async () => {
    const write = fake(json(429, {}, { "retry-after": "0" }), dataset());
    await expect(client(write.fetch, { maxRetries: 2 }).datasets.create({ new_dataset_name: "x" })).rejects.toBeInstanceOf(RateLimitError);
    expect(write.calls).toHaveLength(1);
    const read = fake(json(429, {}, { "retry-after": "0" }), json(200, { status: true, result: { datasets: [], total_pages: 1 } }));
    await client(read.fetch, { maxRetries: 2 }).datasets.list().firstPage();
    expect(read.calls).toHaveLength(2);
  });

  test("a 429 that reports completed batch items is returned with its body, not resent", async () => {
    const partial = {
      status: false,
      error: "Evaluation rate limit reached",
      completed_results: [{ eval_id: "eval-0", value: "Pass" }],
      failed_index: 1,
    };
    const { fetch, calls } = fake(json(429, partial), json(200, { status: true, result: {} }));
    const failure = await client(fetch, { maxRetries: 2 })
      .request("POST", "/sdk/api/v1/new-eval/", { body: { inputs: { input: ["a", "b"], output: ["A", "B"] }, is_async: false } }, withIdempotencyKey(undefined, "batch-key"))
      .catch((error: unknown) => error);
    expect(failure).toBeInstanceOf(RateLimitError);
    expect((failure as RateLimitError).body).toEqual(partial);
    expect(calls).toHaveLength(1);
  });

  test.each([
    { status: false, completed_results: [{ eval_id: "eval-0" }] },
    { status: false, completed_results: [{ eval_id: "eval-0" }], failed_index: null },
  ])("a 429 with completed items and no failed_index is returned with its body, not resent: %j", async (partial) => {
    const { fetch, calls } = fake(json(429, partial), json(200, { status: true, result: {} }));
    const failure = await client(fetch, { maxRetries: 2 })
      .request("POST", "/sdk/api/v1/new-eval/", { body: { inputs: { input: ["a", "b"], output: ["A", "B"] }, is_async: false } }, withIdempotencyKey(undefined, "batch-key"))
      .catch((error: unknown) => error);
    expect(failure).toBeInstanceOf(RateLimitError);
    expect((failure as RateLimitError).body).toEqual(partial);
    expect(calls).toHaveLength(1);
  });

  test.each([
    {},
    { completed_results: [], failed_index: 0 },
    { completed_results: [] },
    { completed_results: "eval-0", failed_index: 1 },
    { result: { completed_results: [{ eval_id: "eval-0" }], failed_index: 1 } },
  ])("a 429 without completed batch items is still retried: %j", async (body) => {
    const { fetch, calls } = fake(json(429, body, { "retry-after": "0" }), json(200, { status: true, result: { ok: 1 } }));
    expect(await client(fetch, { maxRetries: 1 }).request("POST", "/sdk/api/v1/new-eval/", { body: {} }, withIdempotencyKey(undefined, "batch-key"))).toEqual({ ok: 1 });
    expect(calls).toHaveLength(2);
  });

  test("a 429 whose body is a list is still retried", async () => {
    const { fetch, calls } = fake(json(429, [1], { "retry-after": "0" }), json(200, { status: true, result: { ok: 1 } }));
    expect(await client(fetch, { maxRetries: 1 }).request("POST", "/sdk/api/v1/new-eval/", { body: {} }, withIdempotencyKey(undefined, "batch-key"))).toEqual({ ok: 1 });
    expect(calls).toHaveLength(2);
  });

  const ENV = "11111111-1111-4111-8111-11111111111a";
  const ok = () => json(200, { status: true, result: { ok: true } });
  const rateLimitedOnce = (retryAfter = "0") => fake(json(429, { detail: "slow down" }, { "retry-after": retryAfter }), ok);
  const keyOf = (seen: Seen) => new Headers(seen.headers).get("idempotency-key");
  const callerKeyed: Array<[string, RequestOptions | undefined]> = [
    ["no options", undefined],
    ["an Idempotency-Key header", { headers: { "Idempotency-Key": "caller-chosen-key" } }],
    ["an idempotencyKey option", { idempotencyKey: "caller-chosen-key" }],
  ];

  test.each(["POST", "PATCH"].flatMap((method) => callerKeyed.map(([name, options]) => [method, name, options] as [string, string, RequestOptions | undefined])))(
    "a %s answered 429 is sent once and raises (%s)",
    async (method, _name, options) => {
      const { fetch, calls } = rateLimitedOnce();
      const error = (await client(fetch, { maxRetries: 2 }).request(method, "/x/", { body: { a: 1 } }, options).catch((e: unknown) => e)) as RateLimitError;
      expect(error).toBeInstanceOf(RateLimitError);
      expect(error.status).toBe(429);
      expect(calls.map((c) => [c.method, c.url])).toEqual([[method, `${BASE}/x/`]]);
    },
  );

  test.each(["GET", "PUT", "DELETE"])("a %s answered 429 is still retried", async (method) => {
    const { fetch, calls } = rateLimitedOnce();
    expect(await client(fetch, { maxRetries: 2 }).request(method, "/x/")).toEqual({ ok: true });
    expect(calls.map((c) => c.method)).toEqual([method, method]);
  });

  test.each(["POST", "PATCH"])("options from the generated key helper retry a %s answered 429 with the same key", async (method) => {
    const { fetch, calls } = rateLimitedOnce();
    expect(await client(fetch, { maxRetries: 2 }).request(method, "/x/", { body: { a: 1 } }, withIdempotencyKey(undefined, "generated-key"))).toEqual({ ok: true });
    expect(calls.map(keyOf)).toEqual(["generated-key", "generated-key"]);
    expect(calls[0].body).toBe(calls[1].body);
  });

  test("a marked POST with a different sent key does not retry a 429", async () => {
    const { fetch, calls } = rateLimitedOnce();
    const marked = withIdempotencyKey(undefined, "generated-key");
    marked.headers = { "Idempotency-Key": "caller-key" };
    await expect(client(fetch, { maxRetries: 1 }).request("POST", "/x/", { body: { a: 1 } }, marked)).rejects.toBeInstanceOf(RateLimitError);
    expect(calls.map((c) => [c.method, keyOf(c)])).toEqual([["POST", "caller-key"]]);
  });

  test.each([
    { failure: "503", reply: () => json(503, { detail: "busy" }), error: InternalServerError },
    { failure: "timeout", reply: () => Object.assign(new Error("timed out"), { name: "TimeoutError" }), error: APIConnectionError },
  ])("a marked POST is not retried after a $failure", async ({ reply, error }) => {
    const { fetch, calls } = fake(reply, ok);
    const marked = withIdempotencyKey(undefined, "generated-key");
    await expect(client(fetch, { maxRetries: 1 }).request("POST", "/x/", { body: { a: 1 } }, marked)).rejects.toBeInstanceOf(error);
    expect(calls.map((c) => [c.method, keyOf(c)])).toEqual([["POST", "generated-key"]]);
  });

  test("simulation.jobs.create keeps its generated key when retrying a 429", async () => {
    const { fetch, calls } = rateLimitedOnce();
    const params = { agent: { kind: "existing" }, artifacts: { level: "standard" } };
    await client(fetch, { maxRetries: 1 }).simulation.jobs.create(params);
    expect(calls.map((c) => c.method)).toEqual(["POST", "POST"]);
    const key = keyOf(calls[0]);
    expect(key).toBeTruthy();
    expect(keyOf(calls[1])).toBe(key);
    expect(JSON.parse(calls[0].body as string)).toEqual(params);
    expect(calls[1].body).toBe(calls[0].body);
  });

  test("a keyed generated operation retries a 429 with the same key", async () => {
    const given = rateLimitedOnce();
    await client(given.fetch, { maxRetries: 2 }).simulation.environments.run(ENV, { scenario_ids: ["refund-flow"], idempotencyKey: "run-1" });
    expect(given.calls.map(keyOf)).toEqual(["run-1", "run-1"]);
    expect(given.calls[0].body).toBe(given.calls[1].body);
    const made = rateLimitedOnce();
    await client(made.fetch, { maxRetries: 2 }).simulation.environments.run(ENV, { scenario_ids: ["refund-flow"] });
    expect(made.calls).toHaveLength(2);
    expect(keyOf(made.calls[1])).toBe(keyOf(made.calls[0]));
  });

  test("a POST re-issued as a GET after a 303 retries that GET on 429", async () => {
    const { fetch, calls } = fake(new Response(null, { status: 303, headers: { location: "/done/" } }), json(429, {}, { "retry-after": "0" }), ok);
    expect(await client(fetch, { maxRetries: 2 }).request("POST", "/x/", { body: { a: 1 } })).toEqual({ ok: true });
    expect(calls.map((c) => [c.method, c.url])).toEqual([["POST", `${BASE}/x/`], ["GET", `${BASE}/done/`], ["GET", `${BASE}/done/`]]);
  });

  test("a caller cannot make its own options replay-safe", async () => {
    const marked = withIdempotencyKey(undefined, "generated-key");
    expect(marked).toEqual({ headers: { "Idempotency-Key": "generated-key" } });
    expect(Reflect.ownKeys(marked)).toEqual(["headers"]);
    const notMarked: Array<RequestOptions | undefined> = [
      { ...marked },
      Object.assign({}, marked),
      { ...marked, headers: { "Idempotency-Key": "other" } },
      JSON.parse(JSON.stringify(marked)) as RequestOptions,
      new Proxy(marked, {}),
      operationOptions({ headers: { "Idempotency-Key": "caller-chosen-key" } }, { "X-Context-Resolution": "lease" }),
    ];
    for (const options of notMarked) {
      const { fetch, calls } = rateLimitedOnce();
      await expect(client(fetch, { maxRetries: 2 }).request("POST", "/x/", { body: { a: 1 } }, options)).rejects.toBeInstanceOf(RateLimitError);
      expect(calls).toHaveLength(1);
    }
    const keyed = rateLimitedOnce();
    await client(keyed.fetch, { maxRetries: 2 }).request("POST", "/x/", { body: { a: 1 } }, operationOptions(undefined, { "Idempotency-Key": "generated-key" }));
    expect(keyed.calls.map(keyOf)).toEqual(["generated-key", "generated-key"]);
  });

  test("a retried response is released before the wait, and a body that fails mid-read is a transport error", async () => {
    let cancelled = 0;
    const busy = () => {
      const stream = new ReadableStream<Uint8Array>({ start(c) { c.enqueue(new TextEncoder().encode('{"detail": "busy"}')); }, cancel() { cancelled++; } });
      return new Response(stream, { status: 503, headers: { "content-type": "application/json", "retry-after": "0" } });
    };
    const first = fake(busy, json(200, { status: true, result: { datasets: [], total_pages: 1 } }));
    await client(first.fetch, { maxRetries: 1 }).datasets.list().firstPage();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(cancelled).toBe(1);

    const torn = () => new Response(new ReadableStream({ start(c) { c.error(new Error("socket hang up")); } }), { status: 200, headers: { "content-type": "application/json" } });
    const once = fake(torn);
    await expect(client(once.fetch).datasets.list().firstPage()).rejects.toBeInstanceOf(APIConnectionError);
    const retried = fake(torn, json(200, { status: true, result: { datasets: [], total_pages: 1 } }));
    await client(retried.fetch, { maxRetries: 1 }).datasets.list().firstPage(); // a GET may be retried after a torn body
    expect(retried.calls).toHaveLength(2);
  });

  test("a connection error is not retried for a write and becomes APIConnectionError", async () => {
    const { fetch, calls } = fake(new TypeError("fetch failed"));
    await expect(client(fetch, { maxRetries: 2 }).datasets.create({ new_dataset_name: "x" })).rejects.toBeInstanceOf(APIConnectionError);
    expect(calls).toHaveLength(1);
  });

  test("requests carry a timeout signal", async () => {
    const { fetch, calls } = fake(dataset());
    await client(fetch, { timeout: 1234 }).datasets.create({ new_dataset_name: "x" });
    expect(calls[0].signal).toBeInstanceOf(AbortSignal);
  });

  test.each([1500.5, 2 ** 31, Infinity])("a timeout of %d ms is accepted and does not end the call at once", async (timeout) => {
    const { fetch, calls } = fake(dataset());
    await client(fetch, { timeout }).datasets.create({ new_dataset_name: "x" });
    await client(fetch).datasets.create({ new_dataset_name: "x" }, { timeout });
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(calls.map((c) => c.signal?.aborted)).toEqual([false, false]);
  });
});

describe("per-call options", () => {
  test("null and undefined are left out of a query list, as they are alone", async () => {
    const { fetch, calls } = fake(json(200, {}));
    await client(fetch).request("GET", "/x/", { query: { ids: ["a", null, undefined, 0, false, ""], none: null } });
    expect([...new URL(calls[0].url).searchParams]).toEqual([["ids", "a"], ["ids", "0"], ["ids", "false"], ["ids", ""]]);
  });

  test("a Date in the query is sent as ISO 8601 text, alone and in a list", async () => {
    const { fetch, calls } = fake(json(200, {}));
    const at = new Date("2026-12-30T10:00:00Z");
    await client(fetch).request("GET", "/x/", { query: { at, days: [at] } });
    expect([...new URL(calls[0].url).searchParams]).toEqual([["at", "2026-12-30T10:00:00.000Z"], ["days", "2026-12-30T10:00:00.000Z"]]);
  });

  test("override headers, timeout and retries for one call only", async () => {
    const { fetch, calls } = fake(json(503, {}, { "retry-after": "0" }), json(200, { status: true, result: { datasets: [], total_pages: 1 } }), dataset());
    const c = client(fetch, { defaultHeaders: { "X-Team": "sdk", "User-Agent": "mine" } });
    await c.datasets.list({}, { headers: { "X-Trace": "t1", "X-Team": "override" }, maxRetries: 1 }).firstPage();
    expect(calls).toHaveLength(2); // the per-call maxRetries allowed one retry of the GET
    expect(calls[1].headers).toMatchObject({ "X-Trace": "t1", "X-Team": "override", "User-Agent": "mine", "X-Api-Key": "k" });
    await c.datasets.create({ new_dataset_name: "x" });
    expect(calls[2].headers).toMatchObject({ "X-Team": "sdk" });
    expect(calls[2].headers["X-Trace"]).toBeUndefined();
  });
});

describe("pagination", () => {
  const page = (items: unknown[], extra: Record<string, unknown>) => json(200, { status: true, result: { datasets: items, ...extra } });

  test("walks total_pages pages starting at the catalog's first page", async () => {
    const { fetch, calls } = fake(page([{ name: "a" }], { total_pages: 2 }), page([{ name: "b" }], { total_pages: 2 }));
    const names: string[] = [];
    for await (const ds of client(fetch).datasets.list({ page_size: 1 })) {
      names.push(ds.name as string);
    }
    expect(names).toEqual(["a", "b"]);
    expect(calls.map((c) => new URL(c.url).searchParams.get("page"))).toEqual(["0", "1"]);
    expect(new URL(calls[0].url).searchParams.get("page_size")).toBe("1");
  });

  test("stops on an empty `next`, respects toArray limits, and firstPage fetches once", async () => {
    const results = (items: unknown[], next: string | null) => json(200, { results: items, next });
    const pages = () => fake(results([{ id: 1 }, { id: 2 }], "more"), results([{ id: 3 }], null));
    const all = pages();
    expect(await client(all.fetch).prompts.list().toArray()).toEqual([{ id: 1 }, { id: 2 }, { id: 3 }]);
    expect(all.calls).toHaveLength(2);
    const limited = pages();
    expect(await client(limited.fetch).prompts.list().toArray(1)).toEqual([{ id: 1 }]);
    expect(limited.calls).toHaveLength(1);
    const once = pages();
    const first = await client(once.fetch).prompts.list().firstPage();
    expect(first.number).toBe(1);
    expect(first.items).toHaveLength(2);
    expect(once.calls).toHaveLength(1);
  });

  test("the pager owns the page cursor: an extraQuery page value does not pin every fetch to one page", async () => {
    // [review 2] `{ extraQuery: { page: 1 } }` used to overwrite the advancing page and fetch page one forever.
    const results = (items: unknown[], next: string | null) => json(200, { results: items, next });
    const { fetch, calls } = fake(results([{ id: 1 }], "more"), results([{ id: 2 }], "more"), results([{ id: 3 }], null));
    expect(await client(fetch).prompts.list({}, { extraQuery: { page: 1, team: "x" } }).toArray(3)).toEqual([{ id: 1 }, { id: 2 }, { id: 3 }]);
    expect(calls.map((c) => new URL(c.url).searchParams.get("page"))).toEqual(["1", "2", "3"]);
    expect(calls.every((c) => new URL(c.url).searchParams.get("team") === "x")).toBe(true); // the other extra fields still apply
  });

  test("toArray(0) fetches nothing", async () => {
    const { fetch, calls } = fake(json(200, { results: [{ id: 1 }], next: null }));
    expect(await client(fetch).prompts.list().toArray(0)).toEqual([]);
    expect(calls).toHaveLength(0);
  });

  test("a list that does not end within the page limit is an error, not a shorter list", async () => {
    const pager = new Pager<number>(async (page) => ({ results: [page], next: "more" }), { page_param: "page", size_param: "limit", first_page: 1, items: "results", next: "next" });
    await expect(pager.toArray()).rejects.toThrow(/truncated after 10000 pages/);
    expect(await pager.toArray(10_000)).toHaveLength(10_000);
  });

  test("a page without its items list is an error, never an empty result", async () => {
    const { fetch } = fake(json(200, { status: true, result: { nope: [] } }));
    await expect(client(fetch).datasets.list().firstPage()).rejects.toThrow(/page has no 'datasets' list/);
  });
});

describe("multipart", () => {
  test.each(["create", "update"] as const)("metadata-only file knowledge base %s uses JSON", async operation => {
    const { fetch, calls } = fake(json(200, { status: true, result: { kb_id: "kb1", kb_name: "x", file_ids: [] } }));
    if (operation === "create") await client(fetch).fileKnowledgeBases.create({ name: "x" });
    else await client(fetch).fileKnowledgeBases.update({ kb_id: "kb1", name: "renamed" });
    expect(calls[0].headers["Content-Type"]).toBe("application/json");
    expect(JSON.parse(calls[0].body as string)).toEqual(operation === "create" ? { name: "x" } : { kb_id: "kb1", name: "renamed" });
  });

  test("fileKnowledgeBases.list paginates through all pages beyond 10 KBs", async () => {
    const allKbs = Array.from({ length: 25 }, (_, i) => ({
      id: `kb-${i}`,
      name: `KB ${i}`,
      files_uploaded: 1,
      status: "Completed",
      updated_at: "2026-01-01T00:00:00Z",
    }));
    const calls: Array<{ url: string }> = [];
    const fetch: typeof globalThis.fetch = async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      calls.push({ url });
      const parsed = new URL(url);
      const pageNumber = Number(parsed.searchParams.get("page_number") ?? 0);
      const start = pageNumber * 10;
      return json(200, {
        status: true,
        result: {
          table_data: allKbs.slice(start, start + 10),
          total_rows: allKbs.length,
        },
      });
    };

    const res = await client(fetch).fileKnowledgeBases.list();
    expect(res.table_data?.map((row) => row?.id)).toEqual(allKbs.map((row) => row.id));
    expect(res.total_rows).toBe(25);
    expect(calls).toHaveLength(3);
  });

  test("sends form fields and files from bytes, named data and paths", async () => {
    const dir = await mkdtemp(join(tmpdir(), "fi-sdk-"));
    const path = join(dir, "notes.txt");
    await writeFile(path, "from a path");
    const { fetch, calls } = fake(json(200, { status: true, result: { kb_id: "kb1", kb_name: "x", file_ids: ["f1", "f2", "f3"] } }));
    const result = await client(fetch).fileKnowledgeBases.create({ name: "x", file: [path, { name: "inline.txt", data: "from a string" }, new Uint8Array([104, 105])] }, { extraBody: { public: false } });
    expect(result.kb_id).toBe("kb1");
    const form = calls[0].body as FormData;
    expect(form).toBeInstanceOf(FormData);
    expect(calls[0].headers["Content-Type"]).toBeUndefined(); // fetch adds the boundary itself
    expect(form.get("name")).toBe("x");
    expect(form.get("public")).toBe("false");
    const files = form.getAll("file") as File[];
    expect(files.map((f) => f.name)).toEqual(["notes.txt", "inline.txt", "upload"]);
    expect(await Promise.all(files.map((f) => f.text()))).toEqual(["from a path", "from a string", "hi"]);
  });

  test("every kind of byte container is uploaded with its content", async () => {
    const padded = new TextEncoder().encode("-hi-");
    const part = padded.subarray(1, 3);
    const shared = new SharedArrayBuffer(2);
    new Uint8Array(shared).set(part);
    const otherRealm = runInNewContext("new Uint8Array([104, 105])") as Uint8Array;
    const kinds: FileInput[] = [Buffer.from("hi"), part, part.slice().buffer, new DataView(padded.buffer, 1, 2), shared, otherRealm, otherRealm.buffer];
    const generated = (function* () {
      yield* part;
    })();
    const items = [[104, 105], ["104", "105"], Uint16Array.from([104, 105]), part.values(), generated, new Set(part), { length: 2, 0: 104, 1: 105 }];
    const contents = [...kinds, ...items, new Blob(["hi"])];
    const file = [...kinds, ...contents.map((data) => ({ name: "a", data }))] as FileInput[];
    const { fetch, calls } = fake(json(200, { status: true, result: {} }));
    await client(fetch).fileKnowledgeBases.create({ name: "x", file });
    const sent = (calls[0].body as FormData).getAll("file") as File[];
    expect(await Promise.all(sent.map((f) => f.text()))).toEqual(file.map(() => "hi"));
    expect(sent.map((f) => f.name)).toEqual(file.map((_, i) => (i < kinds.length ? "upload" : "a")));
  });

  test.each([{ data: "hi" }, { name: "", data: Buffer.from("hi") }, { name: null, data: new Blob(["hi"]) }])("content without a name is uploaded as 'upload' (%#)", async (value) => {
    const { fetch, calls } = fake(json(200, { status: true, result: {} }));
    await client(fetch).fileKnowledgeBases.create({ name: "x", file: [value as unknown as FileInput] });
    const sent = (calls[0].body as FormData).get("file") as File;
    expect([sent.name, await sent.text()]).toEqual(["upload", "hi"]);
  });

  test.each([undefined, "", null])("a File without a name beside it keeps its own (%#)", async (name) => {
    const { fetch, calls } = fake(json(200, { status: true, result: {} }));
    const file = [{ name, data: new File(["hi"], "notes.txt") }] as unknown as FileInput[];
    await client(fetch).fileKnowledgeBases.create({ name: "x", file });
    expect(((calls[0].body as FormData).get("file") as File).name).toBe("notes.txt");
  });

  test("a Blob is never made from shared or resizable memory", async () => {
    const memory = [new SharedArrayBuffer(2), new (ArrayBuffer as any)(2, { maxByteLength: 4 })];
    const values = memory.flatMap((buffer) => [buffer, new Uint8Array(buffer), new DataView(buffer), Buffer.from(buffer)]);
    const parts: unknown[] = [];
    const RealBlob = globalThis.Blob;
    globalThis.Blob = class extends RealBlob {
      constructor(content: any[]) {
        super(content);
        parts.push(...content);
      }
    } as typeof Blob;
    try {
      const { fetch } = fake(json(200, { status: true, result: {} }));
      await client(fetch).fileKnowledgeBases.create({ name: "x", file: [...values, ...values.map((data) => ({ name: "a", data }))] as FileInput[] });
    } finally {
      globalThis.Blob = RealBlob;
    }
    expect(parts).toHaveLength(2 * values.length);
    expect(parts.filter((part: any) => part.buffer instanceof SharedArrayBuffer || part.buffer.resizable)).toEqual([]);
  });

  describe.each(["create", "update"] as const)("fileKnowledgeBases.%s", (operation) => {
    const run = async (file: unknown) => {
      const { fetch, calls } = fake(json(200, { status: true, result: {} }));
      await client(fetch).fileKnowledgeBases[operation]({ kb_id: "kb1", name: "x", file: file as FileInput[] });
      return calls[0].body;
    };

    test.each([[new File(["hi"], "a.txt"), "a.txt"], [{ name: "a.txt", data: "hi" }, "a.txt"], [new Blob(["hi"]), "upload"], [new TextEncoder().encode("hi").buffer, "upload"], [Buffer.from("hi"), "upload"]])(
      "uploads a file given on its own (%#)",
      async (file, name) => {
        const sent = ((await run(file)) as FormData).getAll("file") as File[];
        expect(await Promise.all(sent.map(async (f) => [f.name, await f.text()]))).toEqual([[name, "hi"]]);
      },
    );

    test.each([[undefined], [null], [[]]])("sends no form without a file (%#)", async (file) => {
      expect(await run(file)).toEqual(expect.any(String));
    });

    test.each([[Readable.from(["hi"])], [0], [false]])("refuses a value on its own that is not a file (%#)", async (file) => {
      await expect(run(file)).rejects.toThrow(/a file must be a path/);
    });
  });

  test.each([[Readable.from(["hi"])], [new URL("file:///notes.txt")], [5], [null], [{ name: "a" }], [{ name: "a", data: 5 }], [{ name: "a", data: ["hi"] }], [{ name: "a", data: new Set(["hi"]) }], [{ name: "a", data: { length: 1 } }], [{ name: "a", data: Readable.from(["hi"]) }]])(
    "a value that is not a file is refused before anything is sent (%#)",
    async (value) => {
      const { fetch, calls } = fake(json(200, { status: true, result: {} }));
      await expect(client(fetch).fileKnowledgeBases.create({ name: "x", file: [value as unknown as FileInput] })).rejects.toThrow(/a file must be a path, bytes, a Blob/);
      expect(calls).toHaveLength(0);
    },
  );

  test("a list of plain values is a repeated form field; a list of objects stays one JSON field", async () => {
    const { fetch, calls } = fake(json(200, { status: true, result: { kb_id: "kb1", kb_name: "x", file_ids: [] } }));
    // Include an upload so this exercises the multipart path; metadata-only
    // create/update calls intentionally use JSON.
    await client(fetch).fileKnowledgeBases.create({ name: "x", file: [new Uint8Array([1])] }, { extraBody: { paths: ["a/b.py", "c.txt", null], flags: [true, 2], meta: [{ k: 1 }] } });
    const form = calls[0].body as FormData;
    expect(form.getAll("paths")).toEqual(["a/b.py", "c.txt"]); // DRF's getlist("paths")
    expect(form.getAll("flags")).toEqual(["true", "2"]);
    expect(form.getAll("meta")).toEqual(['[{"k":1}]']);
  });
});
