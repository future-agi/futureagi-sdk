// Dataset rows on their way in and out: which column a cell belongs to, row ids, typed values, CSV text, lookups.
import http from "node:http";
import {
  DataTypeChoices,
  Dataset,
  DatasetTableUtils,
  DatasetValidationError,
  createCell,
  createColumn,
  type DatasetTable,
} from "../index";

const DATASET_ID = "11111111-1111-4111-8111-111111111111";
const ROW_ID = "22222222-2222-4222-8222-222222222222";
const COLUMN = { prompt: "33333333-3333-4333-8333-333333333333", answer: "44444444-4444-4444-8444-444444444444" };

interface Sent {
  method: string;
  url: string;
  body: any;
}

let sent: Sent[];
let server: http.Server;
let base: string;
let answer: (request: Sent) => { status?: number; location?: string; body?: unknown; delayMs?: number };

const table = (rows: unknown[]) => ({
  result: {
    column_config: Object.entries(COLUMN).map(([name, id]) => ({ id, name, data_type: "text", origin_type: "OTHERS" })),
    table: rows,
    metadata: { total_pages: 1, has_more: false },
  },
});

beforeEach(async () => {
  sent = [];
  answer = () => ({ body: table([]) });
  server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (chunk) => (body += chunk));
    req.on("end", () => {
      const request = { method: req.method!, url: req.url!, body: body ? JSON.parse(body) : undefined };
      sent.push(request);
      const { status = 200, location, body: reply = {}, delayMs = 0 } = answer(request);
      setTimeout(() => {
        res.writeHead(status, { "content-type": "application/json", ...(location ? { location } : {}) });
        res.end(JSON.stringify(reply));
      }, delayMs);
    });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  base = `http://127.0.0.1:${(server.address() as { port: number }).port}`;
});

afterEach(async () => {
  server.closeAllConnections();
  await new Promise<void>((resolve) => server.close(() => resolve()));
});

const options = () => ({ fiApiKey: "k", fiSecretKey: "s", fiBaseUrl: base, retryAttempts: 1 });
const dataset = () => new Dataset({ ...options(), datasetConfig: { id: DATASET_ID, name: "d" } });

test("cells that name their column by id are sent with the column's name", async () => {
  await dataset().addRows([
    { order: 1, cells: [{ column_id: COLUMN.prompt, value: "p" }, { column_id: COLUMN.answer, value: "a" }] },
    { cells: [{ column_name: "prompt", value: "q" }] },
  ]);
  const { rows } = sent[sent.length - 1].body;
  expect(rows.map((row: any) => row.cells)).toEqual([
    [{ column_name: "prompt", value: "p" }, { column_name: "answer", value: "a" }],
    [{ column_name: "prompt", value: "q" }],
  ]);
});

test("a cell with an unknown column id is refused before any row is sent", async () => {
  await expect(dataset().addRows([{ cells: [{ column_id: ROW_ID, value: "p" }] }])).rejects.toBeInstanceOf(
    DatasetValidationError,
  );
  expect(sent.map((request) => request.method)).toEqual(["GET"]);
});

test("cells that name their column by name need no extra request", async () => {
  await dataset().addRows([{ cells: [{ column_name: "prompt", value: "q" }] }]);
  expect(sent.map((request) => request.method)).toEqual(["POST"]);
});

test("a downloaded row has the id the server gave it, long cells included", async () => {
  const long = "x".repeat(70_000);
  answer = () => ({ body: table([{ row_id: ROW_ID, order: 0, [COLUMN.prompt]: { cell_value: long } }]) });
  const downloaded = (await dataset().download(undefined, true)) as DatasetTable;
  expect(downloaded.rows.map((row) => row.row_id)).toEqual([ROW_ID]);
  expect(downloaded.rows[0].cells[0]).toMatchObject({ column_id: COLUMN.prompt, row_id: ROW_ID, value: long });
});

test("downloaded rows are added as new rows, however they are copied", async () => {
  answer = () => ({ body: table([{ row_id: ROW_ID, order: 0, [COLUMN.prompt]: { cell_value: "p" } }]) });
  const { rows } = (await dataset().download(undefined, true)) as DatasetTable;
  const copies = [rows, rows.map((row) => ({ ...row })), rows.map(({ id, cells }) => ({ id, cells })), JSON.parse(JSON.stringify(rows))];
  const ids = new Set([ROW_ID]);
  for (const copy of [...copies, ...copies]) {
    await dataset().addRows(copy);
    const [row] = sent[sent.length - 1].body.rows;
    expect(row.cells).toEqual([{ column_name: "prompt", value: "p" }]);
    ids.add(row.id);
  }
  // The server takes a row with an id it knows for a repeated request, and does not store it: each call has a new one.
  expect(ids.size).toBe(1 + 2 * copies.length);
});

test("an id that the caller gives is sent as it is, also with a downloaded row", async () => {
  answer = () => ({ body: table([{ row_id: ROW_ID, order: 0, [COLUMN.prompt]: { cell_value: "p" } }]) });
  const { rows } = (await dataset().download(undefined, true)) as DatasetTable;
  const again = (await dataset().download(undefined, true)) as DatasetTable;
  expect(again.rows[0].id).not.toBe(rows[0].id);
  for (const id of ["my-row-1", DATASET_ID, "d9428888-122b-41e1-b85c-61a38ff2b0a1"]) {
    await dataset().addRows([{ ...rows[0], id }]);
    expect(sent[sent.length - 1].body.rows[0].id).toBe(id);
  }
});

test("structured cells of any size are sent", async () => {
  const value = { messages: ["x".repeat(100_000)] };
  await dataset().addRows([{ cells: [{ column_name: "prompt", value }, { column_name: "answer", value: value.messages }] }]);
  expect(sent[0].body.rows[0].cells.map((cell: any) => cell.value)).toEqual([value, value.messages]);
});

test("a download waits until the server has imported the file", async () => {
  const importing = table([{ row_id: ROW_ID, order: 0 }]);
  Object.assign(importing.result, { is_processing_data: true });
  const done = table([{ row_id: ROW_ID, order: 0, [COLUMN.prompt]: { cell_value: "p" }, [COLUMN.answer]: { cell_value: "a" } }]);
  answer = () => ({ body: sent.length < 3 ? importing : done });
  const downloaded = (await dataset().download(undefined, true)) as DatasetTable;
  expect(DatasetTableUtils.toRecords(downloaded)).toEqual([{ prompt: "p", answer: "a" }]);
});

test("an import that does not finish is waited for once, then its rows are returned with a warning", async () => {
  const importing = table([{ row_id: ROW_ID, order: 0, [COLUMN.prompt]: { cell_value: "p" } }]);
  Object.assign(importing.result, { is_processing_data: true });
  answer = () => ({ body: importing });
  const stuck = dataset();
  const warn = jest.spyOn(console, "warn").mockImplementation(() => {});
  let now = Date.now();
  const clock = jest.spyOn(Date, "now").mockImplementation(() => now);
  try {
    // A column that is there needs no wait.
    expect(await stuck.getColumnId("prompt")).toBe(COLUMN.prompt);
    expect(sent).toHaveLength(1);
    expect(warn).not.toHaveBeenCalled();

    answer = () => {
      now += 61_000;
      return { body: importing };
    };
    const downloaded = (await stuck.download(undefined, true)) as DatasetTable;
    expect(downloaded.rows).toHaveLength(1);
    expect(sent).toHaveLength(3);
    expect(warn).toHaveBeenCalledWith(expect.stringContaining("still importing"));

    expect(await stuck.getColumnId("missing")).toBeNull();
    expect(sent).toHaveLength(4);
  } finally {
    clock.mockRestore();
    warn.mockRestore();
  }
});

test("a column name is looked up as written before it is trimmed", async () => {
  const spaced = table([]);
  spaced.result.column_config.push({ id: ROW_ID, name: " prompt", data_type: "text", origin_type: "OTHERS" });
  answer = () => ({ body: spaced });
  await dataset().addRunPrompt({ name: "n", model: "m", messages: [{ role: "user", content: "{{ prompt}} {{ prompt }}" }] });
  expect(sent[sent.length - 1].body.config.messages[0].content[0].text).toBe(`{{${ROW_ID}}} {{${COLUMN.prompt}}}`);
});

test("keys a template does not require are sent only where they can be inputs", async () => {
  const warn = jest.spyOn(console, "warn").mockImplementation(() => {});
  const mapping = async (config: object, requiredKeysToColumnNames: Record<string, string>) => {
    answer = ({ url }) => ({
      body: url.includes("get-evals") ? { result: [{ id: ROW_ID, eval_id: 0, name: "t", config }] } : table([]),
    });
    await dataset().addEvaluation({ name: "e", evalTemplate: "t", model: "m", requiredKeysToColumnNames });
    return sent[sent.length - 1].body.config.mapping;
  };
  try {
    const declared = { eval_type_id: "CustomPromptEvaluator", required_keys: ["output"] };
    const both = { output: "answer", input: "prompt" };
    const all = { output: COLUMN.answer, input: COLUMN.prompt };
    expect(await mapping(declared, both)).toEqual({ output: COLUMN.answer });
    expect(warn).toHaveBeenCalledWith(expect.stringContaining("'input'"));
    expect(await mapping({ ...declared, optional_keys: ["input"] }, both)).toEqual(all);
    expect(await mapping({ ...declared, eval_type_id: "CustomCodeEval" }, both)).toEqual(all);
    // A mapping shared by several templates or datasets may name more than this one has.
    for (const input of ["", "missing"]) {
      expect(await mapping({ ...declared, optional_keys: ["input"] }, { ...both, input })).toEqual({ output: COLUMN.answer });
    }
    await expect(mapping(declared, { output: "missing" })).rejects.toThrow("Column 'missing'");
  } finally {
    warn.mockRestore();
  }
});

test("an evaluation of a template that declares no keys sends every mapped key", async () => {
  answer = ({ url }) =>
    url.includes("get-evals")
      ? { body: { result: [{ id: ROW_ID, eval_id: 0, name: "My Code Eval", config: {} }] } }
      : { body: table([]) };
  const evaluation = { name: "e", evalTemplate: "my code eval", model: "m" };
  await dataset().addEvaluation({ ...evaluation, requiredKeysToColumnNames: { output: "answer", input: "prompt" } });
  expect(sent[sent.length - 1].body.config.mapping).toEqual({ output: COLUMN.answer, input: COLUMN.prompt });

  const posts = sent.filter((request) => request.method === "POST").length;
  await expect(
    dataset().addEvaluation({ ...evaluation, requiredKeysToColumnNames: { output: "missing" } }),
  ).rejects.toThrow("Column 'missing'");
  expect(sent.filter((request) => request.method === "POST")).toHaveLength(posts);
});

test("an evaluation takes the template with exactly its name, and another case only when one name fits", async () => {
  const templates = (...names: string[]) => {
    const result = names.map((name, i) => ({ id: `template-${i}`, eval_id: 0, name, config: {} }));
    answer = ({ url }) => (url.includes("get-evals") ? { body: { result } } : { body: table([]) });
  };
  const add = async (evalTemplate: string) => {
    await dataset().addEvaluation({ name: "e", evalTemplate, model: "m", requiredKeysToColumnNames: { output: "answer" } });
    return sent[sent.length - 1].body.template_id;
  };
  templates("tts_accuracy", "TTS_accuracy", "other");
  expect(await add("TTS_accuracy")).toBe("template-1");
  expect(await add("tts_accuracy")).toBe("template-0");
  const posts = sent.filter((request) => request.method === "POST").length;
  await expect(add("Tts_Accuracy")).rejects.toThrow(
    "Evaluation template 'Tts_Accuracy' fits more than one evaluator: 'tts_accuracy', 'TTS_accuracy'. Nothing was added. Use the exact name.",
  );
  expect(sent.filter((request) => request.method === "POST")).toHaveLength(posts);
  expect(await add("OTHER")).toBe("template-2");
  // The same name twice, as an own template and a built-in one can have it: the first, as before.
  templates("check", "check");
  expect(await add("Check")).toBe("template-0");
});

test("CSV quotes names and values that need it, and keeps the header of a dataset without rows", () => {
  const columns = [{ id: "c1", name: 'a, "b"', data_type: DataTypeChoices.TEXT }];
  const rows = [{ id: ROW_ID, cells: [{ column_id: "c1", value: "x\ry" }] }];
  expect(DatasetTableUtils.toCsv({ id: "d", columns, rows })).toBe('"a, ""b"""\n"x\ry"');
  expect(DatasetTableUtils.toCsv({ id: "d", columns, rows: [] })).toBe('"a, ""b"""');
});

test("a lookup that is redirected finds the dataset instead of creating a second one", async () => {
  answer = ({ url }) =>
    url.startsWith("/v2/")
      ? { body: { result: { datasets: [{ dataset_id: DATASET_ID, name: "a b" }] } } }
      : { status: 301, location: `/v2${url}` };
  expect((await Dataset.open("a b", options())).getConfig().id).toBe(DATASET_ID);
  expect(sent.map((request) => request.method)).toEqual(["GET", "GET"]);
});

test("a redirect that drops the name is an error, not a missing dataset", async () => {
  answer = ({ url }) =>
    url === "/elsewhere/model-hub/develops/get-datasets-names/"
      ? { body: { result: { datasets: [] } } }
      : { status: 301, location: "/elsewhere/model-hub/develops/get-datasets-names/" };
  await expect(Dataset.open("d", options())).rejects.toThrow("redirected");
  expect(sent.some((request) => request.method === "POST")).toBe(false);
});

test("the client's timeout applies to dataset calls from 1000 ms on, and a shorter one is ignored with one warning", async () => {
  answer = () => ({ body: table([]), delayMs: 1_300 });
  const warn = jest.spyOn(console, "warn").mockImplementation(() => {});
  try {
    const lookup = (timeout: number) =>
      new Dataset({ ...options(), timeout, datasetConfig: { id: DATASET_ID, name: "d" } }).getColumnId("prompt");
    const applied = expect(lookup(1_000)).rejects.toMatchObject({ code: "ECONNABORTED" });
    expect(warn).not.toHaveBeenCalled();
    expect(await Promise.all([lookup(30), lookup(999)])).toEqual([COLUMN.prompt, COLUMN.prompt]);
    await applied;
    expect(warn.mock.calls).toEqual([[expect.stringContaining("timeout is in milliseconds")]]);
  } finally {
    warn.mockRestore();
  }
});

test("an optimization names the dataset's evaluations when the server lists none for the column", async () => {
  answer = ({ url }) =>
    url.includes("metrics/by-column")
      ? { body: { status: true, result: [] } }
      : url.includes("eval-stats")
        ? { body: { status: true, result: [{ id: "template-1", name: "one_line", result: [{ id: "evaluation-1", name: "e" }] }] } }
        : { body: table([]) };
  await dataset().addOptimization({ optimizationName: "o", promptColumnName: "prompt" });
  expect(sent.find((request) => request.url.includes("eval-stats"))?.url).toContain(`column_ids=${COLUMN.prompt}`);
  expect(sent[sent.length - 1].body).toMatchObject({
    user_eval_template_ids: ["evaluation-1"],
    user_eval_template_mapping: { "evaluation-1": "evaluation-1" },
  });
});

test("a run prompt may write spaces around a column name", async () => {
  await dataset().addRunPrompt({ name: "n", model: "m", messages: [{ role: "user", content: "{{ prompt }} {{prompt}}" }] });
  expect(sent[sent.length - 1].body.config.messages[0].content[0].text).toBe(`{{${COLUMN.prompt}}} {{${COLUMN.prompt}}}`);
});

test("a source is sent with a model type also when the config has none", async () => {
  answer = () => ({ body: { result: { dataset_id: DATASET_ID, dataset_name: "d" } } });
  await Dataset.createDataset({ name: "d" }, { name: "squad", split: "train" }, options());
  expect(sent[0].body.model_type).toBe("GenerativeLLM");
});

test("rows in memory as a source, and names and texts over the limits, are refused with a DatasetValidationError", async () => {
  const config = { name: "d" };
  await expect(Dataset.createDataset(config, [{ a: 1 }] as any, options())).rejects.toBeInstanceOf(DatasetValidationError);
  expect(sent).toHaveLength(0);
  expect(() => createColumn({ name: " ", data_type: DataTypeChoices.TEXT })).toThrow(DatasetValidationError);
  expect(() => createCell({ value: "x".repeat(70_000) })).toThrow(DatasetValidationError);
});
