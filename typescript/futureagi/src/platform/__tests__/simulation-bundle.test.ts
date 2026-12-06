import { Client } from "../client";
import type { FetchLike } from "../transport";

const bundle = {
  bundle_artifact_id: "11111111-1111-4111-8111-111111111111",
  digest: `sha256:${"a".repeat(64)}`,
  source_digest: `sha256:${"b".repeat(64)}`,
  generator_version: "2.0.0",
};

function client(fetch: FetchLike): Client {
  return new Client({ apiKey: "k", secretKey: "s", baseUrl: "https://backend.test", fetch });
}

test("uploadBundle sends the authoring archive as a multipart file and reads provenance", async () => {
  const fetch: FetchLike = async (url, init) => {
    expect(url).toBe("https://backend.test/simulate/api/harness-jobs/bundles/");
    expect(init.method).toBe("POST");
    const form = init.body as FormData;
    expect(form).toBeInstanceOf(FormData);
    const file = form.get("file") as File;
    expect(file.name).toBe("authoring.tgz");
    expect(await file.text()).toBe("authoring-archive-bytes");
    return new Response(JSON.stringify(bundle), { status: 201, headers: { "content-type": "application/json" } });
  };
  const result = await client(fetch).simulation.jobs.uploadBundle({
    file: { name: "authoring.tgz", data: "authoring-archive-bytes" },
  });
  expect(result).toEqual(bundle);
});

test("secrets.compare posts candidate values and returns only per-name statuses", async () => {
  const values = { NEW_KEY: "synthetic-0", SAME_KEY: "synthetic-1", CHANGED_KEY: "synthetic-2" };
  const statuses = { NEW_KEY: "new", SAME_KEY: "unchanged", CHANGED_KEY: "different" };
  const fetch: FetchLike = async (url, init) => {
    expect(url).toBe("https://backend.test/simulate/api/harness-environments/env-1/secrets/compare/");
    expect(init.method).toBe("POST");
    if (JSON.stringify(JSON.parse(init.body as string)) !== JSON.stringify({ values })) {
      throw new Error("Secret comparison request shape mismatch");
    }
    return new Response(JSON.stringify(statuses), { status: 200, headers: { "content-type": "application/json" } });
  };
  const result = await client(fetch).simulation.environments.secrets.compare("env-1", { values });
  expect(result).toEqual(statuses);
  if (Object.values(values).some(value => JSON.stringify(result).includes(value))) {
    throw new Error("Secret value leaked");
  }
});
