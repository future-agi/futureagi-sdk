import { Client } from "../client";
import { APIError } from "../errors";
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

test("uploadSecretFile uploads arbitrary credential files and returns the staged reference", async () => {
  const staged = {
    environment_name: "SERVICE_CREDENTIALS",
    secret_ref: { manager: "platform-vault", key: "staged-file", version: "1", purpose: "target_provider" },
    size: 16,
  };
  const fetch: FetchLike = async (url, init) => {
    expect(url).toBe("https://backend.test/simulate/api/harness-jobs/secret-files/");
    expect(init.method).toBe("POST");
    const form = init.body as FormData;
    expect(form.get("environment_name")).toBe("SERVICE_CREDENTIALS");
    const file = form.get("file") as File;
    expect(file.name).toBe("credential.bin");
    expect(await file.text()).toBe("credential-bytes");
    return new Response(JSON.stringify(staged), { status: 201 });
  };
  const result = await client(fetch).simulation.jobs.uploadSecretFile({
    file: { name: "credential.bin", data: "credential-bytes" }, environment_name: "SERVICE_CREDENTIALS",
  });
  expect(result).toEqual(staged);
});

test("uploadBundle replays the complete file after a 429", async () => {
  let attempts = 0;
  const fetch: FetchLike = async (_url, init) => {
    const file = (init.body as FormData).get("file") as File;
    expect(file.name).toBe("authoring.tgz");
    expect(await file.text()).toBe("complete-archive-contents");
    if (++attempts === 1) {
      return new Response(JSON.stringify({ detail: "Throttled" }), { status: 429, headers: { "Retry-After": "0" } });
    }
    return new Response(JSON.stringify(bundle), { status: 201 });
  };
  expect(await client(fetch).simulation.jobs.uploadBundle({
    file: { name: "authoring.tgz", data: new TextEncoder().encode("complete-archive-contents") },
  })).toEqual(bundle);
  expect(attempts).toBe(2);
});

test.each([[422, "bundle_archive_invalid"], [500, "server_error"]] as const)(
  "uploadBundle surfaces %s without retrying", async (status, code) => {
    let attempts = 0;
    const fetch: FetchLike = async () => {
      attempts++;
      return new Response(JSON.stringify({ error: code, message: "Upload refused" }), { status });
    };
    await expect(client(fetch).simulation.jobs.uploadBundle({ file: new Uint8Array([1]) })).rejects.toMatchObject({ status, code });
    expect(attempts).toBe(1);
  },
);

test("compare errors do not include candidate values", async () => {
  const candidate = "synthetic-private-candidate";
  const fetch: FetchLike = async (_url, init) => {
    expect(JSON.parse(init.body as string)).toEqual({ values: { TOKEN: candidate } });
    return new Response(JSON.stringify({ detail: "Invalid credential names" }), { status: 400 });
  };
  const error = await client(fetch).simulation.environments.secrets.compare("env-1", { values: { TOKEN: candidate } }).catch(e => e);
  expect(error).toBeInstanceOf(APIError);
  expect(error.status).toBe(400);
  expect(String(error)).not.toContain(candidate);
  expect(JSON.stringify(error)).not.toContain(candidate);
});

test("secrets.compare retries after a 429", async () => {
  let attempts = 0;
  const fetch: FetchLike = async (_url, init) => {
    expect(JSON.parse(init.body as string)).toEqual({ values: { TOKEN: "synthetic" } });
    if (++attempts === 1) {
      return new Response(JSON.stringify({ detail: "Throttled" }), { status: 429, headers: { "Retry-After": "0" } });
    }
    return new Response(JSON.stringify({ TOKEN: "unchanged" }), { status: 200 });
  };
  const result = await client(fetch).simulation.environments.secrets.compare("env-1", { values: { TOKEN: "synthetic" } });
  expect(result).toEqual({ TOKEN: "unchanged" });
  expect(attempts).toBe(2);
});
