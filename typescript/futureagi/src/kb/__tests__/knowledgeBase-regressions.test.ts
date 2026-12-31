import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { KnowledgeBase, formatKnowledgeBaseError } from "../client";

describe("KnowledgeBase regression fixes", () => {
  afterEach(() => jest.restoreAllMocks());

  test("accepts Markdown uploads and sends text/markdown", async () => {
    const directory = await mkdtemp(join(tmpdir(), "fi-kb-regression-"));
    const filePath = join(directory, "notes.md");
    await writeFile(filePath, "# Notes\n");
    const request = jest.spyOn(KnowledgeBase.prototype as any, "request").mockResolvedValue({
      kb_id: "kb-1",
      kb_name: "docs",
      file_ids: ["file-1"],
    });
    try {
      const client = new KnowledgeBase(undefined, {
        fiApiKey: "key",
        fiSecretKey: "secret",
        fiBaseUrl: "https://api.example.test",
      });
      await client.createKb("docs", [filePath]);
      const body = (request.mock.calls[0]![0] as any).data as FormData;
      const file = body.get("file") as File;
      expect(file.name).toBe("notes.md");
      expect(file.type).toBe("text/markdown");
    } finally {
      await rm(directory, { recursive: true, force: true });
    }
  });

  test("a directory upload skips hidden files, and an update error names its cause", async () => {
    const directory = await mkdtemp(join(tmpdir(), "fi-kb-regression-"));
    const request = jest.spyOn(KnowledgeBase.prototype as any, "request").mockResolvedValue({
      kb_id: "kb-1",
      kb_name: "docs",
      file_ids: ["file-1"],
    });
    try {
      await writeFile(join(directory, ".DS_Store"), "x");
      await writeFile(join(directory, "notes.md"), "# Notes\n");
      const client = new KnowledgeBase(undefined, {
        fiApiKey: "key",
        fiSecretKey: "secret",
        fiBaseUrl: "https://api.example.test",
      });
      await client.createKb("docs", directory);
      const body = (request.mock.calls[0]![0] as any).data as FormData;
      expect(body.getAll("file").map((file) => (file as File).name)).toEqual(["notes.md"]);

      const missing = join(directory, "missing.md");
      request.mockResolvedValueOnce({ result: { table_data: [{ id: "kb-1", name: "docs" }] } });
      await expect(client.updateKb({ kbName: "docs", filePaths: missing })).rejects.toThrow(missing);
    } finally {
      await rm(directory, { recursive: true, force: true });
    }
  });

  test("formats structured backend details as readable JSON", () => {
    expect(formatKnowledgeBaseError({ file: ["is corrupt"] })).toBe('{"file":["is corrupt"]}');
  });
});
