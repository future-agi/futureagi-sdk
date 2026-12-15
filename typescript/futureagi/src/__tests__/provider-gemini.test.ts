import { createServer } from "node:http";
import type { AddressInfo } from "node:net";

import { ModelProvider, ProviderAPIKeyClient } from "../api/apikeys";

test("Google saves and looks up a canonical Gemini key", async () => {
  const writes: string[] = [];
  const row = { provider: "gemini", key: "synthetic-provider-key" };
  const server = createServer((req, res) => {
    let body = "";
    req.setEncoding("utf8");
    req.on("data", (chunk: string) => {
      body += chunk;
    });
    req.on("end", () => {
      if (req.method === "POST") writes.push(body);
      res.writeHead(200, { "Content-Type": "application/json", Connection: "close" });
      res.end(req.method === "GET" ? JSON.stringify({ results: [{ provider: "openai" }, row] }) : "{}");
    });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    const options = {
      fiApiKey: "fixture-key",
      fiSecretKey: "fixture-secret",
      fiBaseUrl: `http://127.0.0.1:${(server.address() as AddressInfo).port}`,
    };
    const apiKey = { provider: ModelProvider.GOOGLE, key: row.key };
    await expect(ProviderAPIKeyClient.setApiKey(apiKey, options)).resolves.toEqual(apiKey);
    expect(writes.map((body) => JSON.parse(body))).toEqual([row]);
    await expect(ProviderAPIKeyClient.getApiKey(ModelProvider.GOOGLE, options)).resolves.toEqual(row);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});
