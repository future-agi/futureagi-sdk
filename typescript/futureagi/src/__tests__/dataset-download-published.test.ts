// Dataset downloads that worked with 0.4.0: from a server that says nothing about pages, and without a file path.
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import http from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { Dataset, type DatasetTable } from "../index";

let server: http.Server;
let base: string;
let pages: string[];
let answer: (index: number, size: number) => { rows: string[]; metadata?: Record<string, unknown> };
const home = process.cwd();
let folder: string;

beforeEach(async () => {
  pages = [];
  answer = () => ({ rows: ["r0"], metadata: { total_pages: 1 } });
  server = http.createServer((req, res) => {
    const query = new URL(req.url!, "http://localhost").searchParams;
    pages.push(query.get("current_page_index")!);
    const { rows, metadata } = answer(Number(query.get("current_page_index")), Number(query.get("page_size")));
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify({
      result: {
        column_config: [{ id: "c", name: "text", data_type: "text" }],
        table: rows.map((value) => ({ row_id: value, c: { cell_value: value } })),
        metadata,
      },
    }));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  base = `http://127.0.0.1:${(server.address() as { port: number }).port}`;
  folder = join(mkdtempSync(join(tmpdir(), "dataset-download-")), "cwd");
  mkdirSync(join(folder, "team"), { recursive: true });
  process.chdir(folder);
});

afterEach(async () => {
  process.chdir(home);
  rmSync(join(folder, ".."), { recursive: true, force: true });
  server.closeAllConnections();
  await new Promise<void>((resolve) => server.close(() => resolve()));
});

const dataset = (name = "d", config = {}) =>
  new Dataset({ fiApiKey: "k", fiSecretKey: "s", fiBaseUrl: base, retryAttempts: 1, ...config, datasetConfig: { id: "id", name } as never });

describe("a server without page information", () => {
  test.each<[number, string[], Record<string, unknown> | undefined]>([
    [3, ["0"], undefined],
    [499, ["0"], undefined],
    [500, ["0", "1"], undefined],
    [501, ["0", "1"], {}],
    [1100, ["0", "1", "2"], { total_rows: 1100 }],
  ])("gives all of %i rows", async (total, requested, metadata) => {
    const rows = Array.from({ length: total }, (_, i) => `r${i}`);
    answer = (index, size) => ({ rows: rows.slice(index * size, (index + 1) * size), metadata });
    const table = (await dataset().download(undefined, true)) as DatasetTable;
    expect(table.rows.map((row) => row.row_id)).toEqual(rows);
    expect(pages).toEqual(requested);
  });

  test("that sends the same page again gives its rows once, with a warning", async () => {
    const warn = jest.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      answer = (_index, size) => ({ rows: Array.from({ length: size }, (_, i) => `r${i}`) });
      expect(((await dataset().download(undefined, true)) as DatasetTable).rows).toHaveLength(500);
      expect(pages).toEqual(["0", "1"]);
      expect(warn.mock.calls).toEqual([[expect.stringContaining("may be incomplete")]]);
    } finally {
      warn.mockRestore();
    }
  });
});

describe("without a file path", () => {
  test.each(["plain", "team/ds", "my set "])("dataset %j is written to a file of its name", async (name) => {
    await dataset(name).download();
    expect(readFileSync(join(folder, `${name}.csv`), "utf8")).toBe("text\nr0");
  });

  test.each(["../up", "team/../../up", "/up", "..", "team/"])("dataset %j asks for a file path", async (name) => {
    await expect(dataset(name).download()).rejects.toThrow("give download() a file path");
    expect(existsSync(join(folder, "..", "up.csv"))).toBe(false);
  });
});

test("a timeout of Infinity is no limit", async () => {
  await dataset("plain", { timeout: Infinity }).download();
  expect(existsSync(join(folder, "plain.csv"))).toBe(true);
});
