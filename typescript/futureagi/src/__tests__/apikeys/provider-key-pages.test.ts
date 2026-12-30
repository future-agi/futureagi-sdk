// The provider key client against a server that answers in pages, as the Future AGI API does.
import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";

import { ModelProvider, ProviderAPIKeyClient } from "../../api/apikeys";

let providers: string[];
let largestPage: number;
let server: Server;
let options: { fiApiKey: string; fiSecretKey: string; fiBaseUrl: string };

beforeEach(async () => {
  providers = [];
  largestPage = 100;
  server = createServer((req, res) => {
    let body = "";
    req.setEncoding("utf8");
    req.on("data", (chunk: string) => { body += chunk; });
    req.on("end", () => {
      res.writeHead(200, { "Content-Type": "application/json", Connection: "close" });
      if (req.method === "POST") {
        providers.push(JSON.parse(body).provider);
        res.end("{}");
        return;
      }
      const query = new URL(req.url ?? "/", "http://127.0.0.1").searchParams;
      const page = Number(query.get("page") ?? 1);
      const size = Math.min(Number(query.get("limit") ?? 10), largestPage);
      const more = page * size < providers.length;
      res.end(JSON.stringify({
        count: providers.length,
        next: more ? `http://other.example.invalid/model-hub/api-keys/?page=${page + 1}` : null,
        results: providers.slice((page - 1) * size, page * size).map((provider) => ({ provider, masked_actual_key: "sk-***" })),
      }));
    });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  options = {
    fiApiKey: "fixture-key",
    fiSecretKey: "fixture-secret",
    fiBaseUrl: `http://127.0.0.1:${(server.address() as AddressInfo).port}`,
  };
});

afterEach(() => new Promise<void>((resolve) => server.close(() => resolve())));

test.each([100, 10])("every page of stored keys is read, %i keys on the largest page", async (size) => {
  largestPage = size;
  providers = Object.values(ModelProvider).slice(0, 23);
  const listed = await ProviderAPIKeyClient.listApiKeys(options);
  expect(listed.map((apiKey) => apiKey.provider)).toEqual(providers);
  const last = providers[22] as ModelProvider;
  await expect(ProviderAPIKeyClient.getApiKey(last, options)).resolves.toMatchObject({ provider: last });
});

test.each([
  ModelProvider.VERTEX_AI, ModelProvider.VERTEX_AI_CHAT, ModelProvider.VERTEX_AI_TEXT, ModelProvider.VERTEX_AI_CODE_TEXT,
])("a key for %s is stored and found under the name of the server", async (provider) => {
  await ProviderAPIKeyClient.setApiKey({ provider, key: "{}" }, options);
  expect(providers).toEqual(["vertex_ai"]);
  await expect(ProviderAPIKeyClient.getApiKey(provider, options)).resolves.toMatchObject({ provider: "vertex_ai" });
});
