// Values of dataset cells in the type of their column, and helpers that return the value of a cell.
import { Client, DataTypeChoices, DatasetTableUtils, type DatasetTable, type SourceChoices } from "../index";

/** The values that records hold for a column with these cells. */
function valuesOf(data_type: string, cells: unknown[]): unknown[] {
  const table: DatasetTable = {
    id: "d",
    columns: [{ id: "c", name: "value", data_type: data_type as DataTypeChoices }],
    rows: cells.map((value, i) => ({ id: `r${i}`, cells: [{ column_id: "c", value }] })),
  };
  const jsonl = DatasetTableUtils.toJsonl(table).trim().split("\n");
  const records = DatasetTableUtils.toRecords(table);
  expect(jsonl.map((line) => JSON.parse(line))).toEqual(records);
  return records.map((record) => record.value);
}

test.each<[string, unknown[], unknown[]]>([
  ["boolean", ["True", "false", "1", "0", "Passed", "Failed", "1.0", "0.0"], [true, false, true, false, true, false, true, false]],
  ["integer", ["0", "-7", "9007199254740991", " 7 ", "3.0"], [0, -7, 9007199254740991, 7, 3]],
  ["float", ["0", "1.5", "-0.1", "0.30000000000000004", "1e+300", "12"], [0, 1.5, -0.1, 0.30000000000000004, 1e300, 12]],
  // Zeros at the end, and another way to write the same value, change nothing.
  ["float", ["12.50", "1.1", "1.10", "100.00", ".5", "2.", "1.5E-7", "1e3"], [12.5, 1.1, 1.1, 100, 0.5, 2, 1.5e-7, 1000]],
  // Decimals stay numbers, also with a plus sign or more digits than a number holds.
  ["float", ["0.33333333333333333333", "+0.05", "0.10000000000000001", "-1.23456789012345678901", "+1.5e3"], [1 / 3, 0.05, 0.1, -1.2345678901234568, 1500]],
  ["json", ['{"a":[1]}', '{"n": 1.50, "e": 2e3}', "broken", "7"], [{ a: [1] }, { n: 1.5, e: 2000 }, "broken", 7]],
  ["persona", ['{"name":"Ann"}'], [{ name: "Ann" }]],
  ["array", ["[1]", '{"a":1}'], [[1], '{"a":1}']],
  ["images", ['["u"]'], [["u"]]],
])("records hold the values of a %s column in its type, and null for an empty cell", (type, cells, values) => {
  expect(valuesOf(type, [...cells, "", " ", null])).toEqual([...values, null, null, null]);
});

test.each<[string, string[]]>([
  ["integer", ["02134", "10001"]],
  ["integer", ["+14155550100", "12"]],
  ["integer", ["9007199254740993", "7"]],
  ["integer", ["1234567890123456789", "1234567890123456790"]],
  ["integer", ["1", "abc"]],
  ["float", ["2.50", "02134.5"]],
  ["float", ["2.5", "+14"]],
  ["float", ["2.5", "1234567890123456789"]],
  ["float", ["2.5", "1234567890123456789.0"]],
  ["float", ["2", "."]],
  ["float", ["2", "1_000"]],
  ["float", ["2", "0x10"]],
  ["float", ["2", "1e400"]],
  ["float", ["2", "nan"]],
  ["float", ["2", "Infinity"]],
  ["boolean", ["True", "maybe"]],
])("a %s column with a cell that a value would change stays text as a whole: %j", (type, cells) => {
  expect(valuesOf(type, cells)).toEqual(cells);
});

test.each(["json", "array", "persona", "images"])("a %s cell with an integer that has too many digits stays text", (type) => {
  const kept = [
    '[{"id": 1234567890123456789}]',
    '[{"id": 1234567890123456790}]',
    '[{"say \\"no\\"": [0.5, -1234567890123456789]}]',
    '[{"x": 1e400}]',
  ];
  // The same digits in a text are no number, and a decimal may have any number of digits.
  const parsed = [
    '[{"id": "1234567890123456789"}]',
    '[{"\\\\": 1.10, "b": 0.0, "c": 1E+2, "d": 1234567890123456800}]',
    '[{"score": 0.33333333333333333333, "list": [0.12345678901234567890, 0.10000000000000001]}]',
  ];
  expect(valuesOf(type, [...kept, ...parsed])).toEqual([...kept, ...parsed.map((text) => JSON.parse(text))]);
});

test("a text column stays as it is", () => {
  expect(valuesOf("text", ["007", "true", "", "1"])).toEqual(["007", "true", "", "1"]);
});

describe("an evaluation without a result is empty, and the results next to it keep their type", () => {
  const STOPPED = "Evaluation failed. Please rerun the evaluation.";
  type State = [value: unknown, status?: string];

  function table(source: string | undefined, data_type: string, cells: State[]): DatasetTable {
    return {
      id: "d",
      columns: [{ id: "c", name: "result", data_type: data_type as DataTypeChoices, source: source as SourceChoices }],
      rows: cells.map(([value, status], i) => ({ id: `r${i}`, cells: [{ column_id: "c", value, status }] })),
    };
  }
  const values = (...of: Parameters<typeof table>) => DatasetTableUtils.toRecords(table(...of)).map((record) => record.result);
  const lines = (...of: Parameters<typeof table>) => DatasetTableUtils.toCsv(table(...of)).split("\n").slice(1);

  // The server keeps the value of the run before in a cell that failed, was stopped or runs again.
  const WITHOUT_RESULT: State[] = [
    ["error", "error"], [STOPPED, "error"], ["Passed", "error"], ["Passed", "running"], ["Passed", "Running"], ["", "running"], [null, "error"],
    ["N/A", "pass"], ["n/a"], ["error"],
  ];

  test.each(["evaluation", "experiment_evaluation", "optimisation_evaluation", "EVALUATION"])("in a pass-fail column of source %s", (source) => {
    const cells: State[] = [["Passed", "pass"], ["Failed", "pass"], ["Failed"], ...WITHOUT_RESULT];
    expect(values(source, "boolean", cells)).toEqual([true, false, false, ...WITHOUT_RESULT.map(() => null)]);
    expect(lines(source, "boolean", cells)).toEqual(["Passed", "Failed", "Failed", ...WITHOUT_RESULT.map(() => "")]);
    // Each of them on its own changes nothing in the others.
    for (const cell of WITHOUT_RESULT) {
      expect(values(source, "boolean", [["Passed", "pass"], cell, ["Failed", "pass"]])).toEqual([true, null, false]);
    }
  });

  test("in a column of scores", () => {
    const cells: State[] = [["1.0", "pass"], ["0.25"], ["0.5", "error"], ["0.5", "running"], ["N/A", "pass"], [STOPPED, "error"]];
    expect(values("evaluation", "float", cells)).toEqual([1, 0.25, null, null, null, null]);
    expect(lines("evaluation", "float", cells)).toEqual(["1.0", "0.25", "", "", "", ""]);
  });

  test("in a column of choices, where N/A and error can be a choice", () => {
    const cells: State[] = [["Good", "pass"], ["Good", "running"], [STOPPED, "error"], ["N/A", "pass"], ["error", "pass"]];
    expect(values("evaluation", "text", cells)).toEqual(["Good", null, null, "N/A", "error"]);
    expect(lines("evaluation", "text", cells)).toEqual(["Good", "", "", "N/A", "error"]);
  });

  test("the column of the reasons still says why", () => {
    const cells: State[] = [["Well said", "pass"], [STOPPED, "error"]];
    expect(values("evaluation_reason", "text", cells)).toEqual(["Well said", STOPPED]);
    expect(lines("evaluation_reason", "text", cells)).toEqual(["Well said", STOPPED]);
  });

  test("a column of your own keeps its values, and only a failed typed cell is null", () => {
    expect(values("OTHERS", "text", [["error", "error"], ["N/A"], ["old", "running"]])).toEqual(["error", "N/A", "old"]);
    expect(values("OTHERS", "boolean", [["true"], ["N/A"]])).toEqual(["true", "N/A"]);
    expect(values("run_prompt", "json", [['{"a":1}', "pass"], ["error", "error"]])).toEqual([{ a: 1 }, null]);
    expect(lines("run_prompt", "json", [["error", "error"]])).toEqual(["error"]);
    expect(values(undefined, "integer", [["1"], ["2", "running"]])).toEqual([1, 2]);
  });

  test("a download into memory has the cells as the server sent them", () => {
    const sent = table("evaluation", "boolean", [["Passed", "error"]]);
    DatasetTableUtils.toRecords(sent);
    expect(JSON.parse(DatasetTableUtils.toJson(sent)).rows[0].cells[0]).toEqual({ column_id: "c", value: "Passed", status: "error" });
  });
});

test("convertValue reads a boolean from the words of the platform, and gives null for a text that says neither", () => {
  const convert = (value: unknown) => DatasetTableUtils.convertValue(value, DataTypeChoices.BOOLEAN);
  expect(["Passed", " true ", "TRUE", "1", true].map(convert)).toEqual([true, true, true, true, true]);
  expect(["Failed", "false", "0", false].map(convert)).toEqual([false, false, false, false]);
  expect(["error", "", "N/A", "running", null, undefined].map(convert)).toEqual([null, null, null, null, null, null]);
});

test("a dataset helper that waits returns the values of cells that are keyed by their column's id", async () => {
  const cell = { cell_value: "Paris", status: "pass" };
  const failed = { cell_value: null, status: "error" };
  const fetch = async (url: string) =>
    new Response(
      JSON.stringify({
        result: url.includes("get-dataset-table")
          ? {
              column_config: [{ id: "col-1", name: "capital", status: "completed" }],
              table: [{ row_id: "r1", order: 0, "col-1": cell }, { row_id: "r2", order: 1, "col-1": failed }],
              metadata: { total_pages: 1, has_more: false },
            }
          : { column_id: "col-1" },
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    );
  const client = new Client({ apiKey: "k", secretKey: "s", baseUrl: "https://backend.test", fetch });
  const done = await client.datasets.runPrompt("ds-1", {
    name: "capital",
    model: "m",
    messages: [{ role: "user", content: "hi" }],
    wait: true,
    pollIntervalMs: 1,
  });
  expect(done.rows).toEqual([
    expect.objectContaining({ row_id: "r1", output: "Paris", cell }),
    expect.objectContaining({ row_id: "r2", output: null, cell: failed }),
  ]);
});
