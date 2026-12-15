import http from "node:http";
import { Annotation } from "../annotations/annotation";
import { KnowledgeBase } from "../kb/client";
import { Prompt } from "../prompt/client";
import { InvalidAuthError } from "../utils/errors";

async function with401Server<T>(fn: (baseUrl: string) => Promise<T>): Promise<T> {
  const server = http.createServer((_req, res) => {
    res.writeHead(401, { "content-type": "application/json" });
    res.end(JSON.stringify({ detail: "Authentication credentials were not provided." }));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", () => resolve()));
  const addr = server.address();
  const port = typeof addr === "object" && addr ? addr.port : 0;
  try {
    return await fn(`http://127.0.0.1:${port}`);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
}

describe("OME-96 HTTP 401 -> InvalidAuthError parity across Annotations, KnowledgeBase, and Prompt", () => {
  test("Annotation client throws InvalidAuthError on HTTP 401 across logAnnotations, getLabels, and listProjects", async () => {
    await with401Server(async (baseUrl) => {
      const client = new Annotation({
        fiApiKey: "k",
        fiSecretKey: "s",
        fiBaseUrl: baseUrl,
        allowInsecureHttp: true,
        timeout: 2000,
      });
      await expect(client.getLabels()).rejects.toThrow(InvalidAuthError);
      await expect(client.listProjects()).rejects.toThrow(InvalidAuthError);
      await expect(
        client.logAnnotations([{ "context.span_id": "sp-1", "annotation.notes": "hi" }]),
      ).rejects.toThrow(InvalidAuthError);
    });
  });

  test("KnowledgeBase throws InvalidAuthError on HTTP 401 during deleteKb name lookup and does not mask it as not found", async () => {
    await with401Server(async (baseUrl) => {
      const kb = new KnowledgeBase(undefined, {
        fiApiKey: "k",
        fiSecretKey: "s",
        fiBaseUrl: baseUrl,
        allowInsecureHttp: true,
        timeout: 2000,
      });
      await expect(kb.deleteKb({ kbNames: "my-kb" })).rejects.toThrow(InvalidAuthError);
      await expect(kb.updateKb({ kbName: "my-kb", newName: "next-kb" })).rejects.toThrow(InvalidAuthError);
      await expect(kb.listKbs()).rejects.toThrow(InvalidAuthError);
    });
  });

  test("Prompt client rejects with InvalidAuthError on HTTP 401 instead of TemplateNotFound", async () => {
    await with401Server(async (baseUrl) => {
      await expect(
        Prompt.getTemplateByName("my-template", {
          fiApiKey: "k",
          fiSecretKey: "s",
          fiBaseUrl: baseUrl,
          allowInsecureHttp: true,
          timeout: 2000,
        }),
      ).rejects.toThrow(InvalidAuthError);
    });
  });
});
