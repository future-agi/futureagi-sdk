// Values of dataset cells in the type of their column, and helpers that return the value of a cell.
import { Client, DataTypeChoices, DatasetTableUtils, type DatasetTable } from "../index";

test("records hold each value in its column's type", () => {
  const cases: Array<[string, unknown, unknown]> = [
    ["boolean", "True", true],
    ["boolean", "false", false],
    ["boolean", "1", true],
    ["boolean", "0", false],
    ["boolean", "Passed", true],
    ["boolean", "Failed", false],
    ["boolean", "1.0", true],
    ["boolean", "0.0", false],
    ["boolean", "error", "error"],
    ["integer", "0", 0],
    ["integer", "-7", -7],
    ["integer", " 7 ", 7],
    // A number only when it loses nothing of the text.
    ...["02134", "+14155550100", "-0", "9007199254740993", "1e3", "abc"].map(
      (text): [string, unknown, unknown] => ["integer", text, text],
    ),
    ["float", "0", 0],
    ["float", "1.5", 1.5],
    ["float", "-0.10", -0.1],
    ["float", ".5", 0.5],
    ["float", "0.30000000000000004", 0.30000000000000004],
    ["float", "1e300", 1e300],
    ["float", "1.5E-7", 1.5e-7],
    ["float", "123456789000000000000000", 1.23456789e23],
    ...["02134.5", "+1.5", "1e400", "1e-400", "0.12345678901234567890", "9007199254740993", "nan", "."].map(
      (text): [string, unknown, unknown] => ["float", text, text],
    ),
    ["json", '{"a":[1]}', { a: [1] }],
    ["persona", '{"name":"Ann"}', { name: "Ann" }],
    ["array", "[1]", [1]],
    ["images", '["u"]', ["u"]],
    ["array", '{"a":1}', '{"a":1}'],
    ["text", "007", "007"],
    ["text", "true", "true"],
    ["text", "", ""],
    ["integer", "", null],
    ["datetime", "", null],
    ["json", "", null],
  ];
  const typed: DatasetTable = {
    id: "d",
    columns: cases.map(([data_type], i) => ({ id: `c${i}`, name: `c${i}`, data_type: data_type as DataTypeChoices })),
    rows: [{ id: "r", cells: cases.map(([, value], i) => ({ column_id: `c${i}`, value })) }],
  };
  expect(Object.values(DatasetTableUtils.toRecords(typed)[0])).toEqual(cases.map(([, , expected]) => expected));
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
