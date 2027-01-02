import { Client } from "../client";

function makeClient(
  responder: (url: URL, method: string, body: unknown) => Response | Promise<Response>,
): Client {
  return new Client({
    apiKey: "test-key",
    secretKey: "test-secret",
    baseUrl: "https://api.futureagi.com",
    fetch: async (input, init) => {
      const parsedBody = typeof init?.body === "string" ? JSON.parse(init.body) : undefined;
      return responder(new URL(input), init?.method ?? "GET", parsedBody);
    },
  });
}

describe("client.projects sampling rate helpers", () => {
  test("reads and updates project sampling rate preserving name when omitted", async () => {
    const seen: Array<{ method: string; path: string; body: unknown }> = [];
    const client = makeClient((url, method, body) => {
      seen.push({ method, path: url.pathname, body });
      if (method === "GET" && url.pathname === "/tracer/project/proj-1/") {
        return new Response(
          JSON.stringify({
            status: true,
            result: {
              id: "proj-1",
              name: "Support Bot",
              model_type: "GenerativeLLM",
              trace_type: "observe",
              sampling_rate: 0.25,
            },
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (method === "POST" && url.pathname === "/tracer/project/update_project_name/") {
        const b = body as Record<string, unknown>;
        return new Response(
          JSON.stringify({
            status: true,
            result: {
              project_id: b.project_id,
              project_name: b.name,
              sampling_rate: { old_rate: 0.25, new_rate: b.sampling_rate },
            },
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ detail: "Not found" }), {
        status: 404,
        headers: { "content-type": "application/json" },
      });
    });

    expect(await client.projects.getSamplingRate("proj-1")).toBe(0.25);

    const res1 = await client.projects.setSamplingRate("proj-1", 0.5);
    expect((res1.sampling_rate as Record<string, unknown>).new_rate).toBe(0.5);

    const res2 = await client.projects.setSamplingRate("proj-1", 1, {
      name: "Support Bot",
      samplingContactAttribute: "user.email",
    });
    expect((res2.sampling_rate as Record<string, unknown>).new_rate).toBe(1);

    expect(seen).toEqual([
      { method: "GET", path: "/tracer/project/proj-1/", body: undefined },
      { method: "GET", path: "/tracer/project/proj-1/", body: undefined },
      {
        method: "POST",
        path: "/tracer/project/update_project_name/",
        body: { project_id: "proj-1", name: "Support Bot", sampling_rate: 0.5 },
      },
      {
        method: "POST",
        path: "/tracer/project/update_project_name/",
        body: {
          project_id: "proj-1",
          name: "Support Bot",
          sampling_rate: 1,
          sampling_contact_attribute: "user.email",
        },
      },
    ]);
  });

  test("rejects invalid sampling rates and blank project IDs without making requests", async () => {
    let called = false;
    const client = makeClient(() => {
      called = true;
      return new Response(JSON.stringify({ status: true, result: {} }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });

    await expect(client.projects.setSamplingRate("proj-1", -0.1, { name: "X" })).rejects.toThrow(RangeError);
    await expect(client.projects.setSamplingRate("proj-1", 1.5, { name: "X" })).rejects.toThrow(RangeError);
    await expect(client.projects.setSamplingRate("proj-1", Number.NaN, { name: "X" })).rejects.toThrow(RangeError);
    await expect(client.projects.getSamplingRate("   ")).rejects.toThrow("projectId is required");
    expect(called).toBe(false);
  });
});
