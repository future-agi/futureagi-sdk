import { Datasets } from "../platform/resources/datasets";
import { runExperiment } from "../experiments/runner";

const ROW_1 = "00000000-0000-4000-8000-000000000001";
const ROW_2 = "00000000-0000-4000-8000-000000000002";

describe("dataset-backed code-first experiments", () => {
  test("client.datasets.getExamples flattens table cells and follows pages", async () => {
    const calls: Array<{ method: string; path: string; query?: Record<string, unknown> }> = [];
    const transport = {
      raw: async (
        method: string,
        path: string,
        args?: { query?: Record<string, unknown> },
      ) => {
        calls.push({ method, path, query: args?.query });
        const page = Number(args?.query?.current_page_index ?? 0);
        if (page === 0) {
          return {
            result: {
              column_config: [{ id: "c1", name: "prompt" }],
              table: [{ id: "row-1", cells: [{ column_id: "c1", value: "hello" }] }],
              metadata: { has_more: true, total: 2 },
            },
          };
        }
        return {
          result: {
            column_config: [{ id: "c1", name: "prompt" }],
            table: [{ row_id: "row-2", cells: [{ column_id: "c1", value: "world" }] }],
            metadata: { has_more: false, total: 2 },
          },
        };
      },
    };
    const datasets = new Datasets(transport as never);
    const result = await datasets.getExamples("dataset-1", { pageSize: 1 });

    expect(result).toEqual({
      examples: [
        { row_id: "row-1", values: { prompt: "hello" } },
        { row_id: "row-2", values: { prompt: "world" } },
      ],
      total: 2,
      has_more: false,
      columns: ["prompt"],
    });
    expect(calls).toHaveLength(2);
    expect(calls[0]).toMatchObject({
      method: "GET",
      path: "/model-hub/develops/dataset-1/get-dataset-table/",
      query: { page_size: 1, current_page_index: 0 },
    });
    expect(calls[1].query).toMatchObject({ current_page_index: 1 });
  });

  test("client.datasets.getExamples encodes search strings as {key, type} objects and passes objects through", async () => {
    const calls: Array<{ query?: Record<string, unknown> }> = [];
    const transport = {
      raw: async (_method: string, _path: string, args?: { query?: Record<string, unknown> }) => {
        calls.push({ query: args?.query });
        return {
          result: {
            column_config: [],
            table: [],
            metadata: { has_more: false },
          },
        };
      },
    };
    const datasets = new Datasets(transport as never);

    await datasets.getExamples("dataset-1", { search: "beta6" });
    expect(JSON.parse(String(calls[0]?.query?.search))).toEqual({ key: "beta6", type: ["text"] });

    await datasets.getExamples("dataset-1", { search: { key: "France", type: ["text", "json"] } });
    expect(JSON.parse(String(calls[1]?.query?.search))).toEqual({ key: "France", type: ["text", "json"] });
  });

  test("runExperiment fetches platform rows and uploads their row_id as example_id", async () => {
    const uploads: Array<{ items: unknown; options: unknown }> = [];
    const result = await runExperiment({
      name: "fetched-run",
      datasetId: "00000000-0000-4000-8000-0000000000d1",
      task: async (row) => `echo:${String(row.prompt)}`,
      upload: true,
      client: {
        datasets: {
          getExamples: async () => ({
            examples: [
              { row_id: ROW_1, values: { prompt: "hello" } },
              { row_id: ROW_2, values: { prompt: "world" } },
            ],
            total: 2,
            has_more: false,
          }),
        },
        experiments: {
          uploadResults: async (items, options) => {
            uploads.push({ items, options });
            return { run_id: "run-1", uploaded_count: items.length };
          },
        },
      },
    });

    expect(result.rows.map((row) => row.rowId)).toEqual([ROW_1, ROW_2]);
    expect(result.uploadResult).toEqual({ run_id: "run-1", uploaded_count: 2 });
    expect(uploads).toHaveLength(1);
    expect(uploads[0].options).toEqual({ datasetId: "00000000-0000-4000-8000-0000000000d1", name: "fetched-run" });
    expect(uploads[0].items).toEqual([
      expect.objectContaining({ row_id: ROW_1, output: "echo:hello" }),
      expect.objectContaining({ row_id: ROW_2, output: "echo:world" }),
    ]);
  });

  test("runExperiment forwards explicit datasetVersionId only when provided", async () => {
    const uploads: Array<{ options: unknown }> = [];
    await runExperiment({
      name: "pinned-run",
      datasetId: "00000000-0000-4000-8000-0000000000d1",
      datasetVersionId: "00000000-0000-4000-8000-0000000000e1",
      dataset: [{ row_id: ROW_1, prompt: "hi" }],
      task: (row) => String(row.prompt),
      upload: true,
      client: {
        experiments: {
          uploadResults: async (_items, options) => {
            uploads.push({ options });
            return { run_id: "run-pinned" };
          },
        },
      },
    });
    expect(uploads).toEqual([
      { options: { datasetId: "00000000-0000-4000-8000-0000000000d1", datasetVersionId: "00000000-0000-4000-8000-0000000000e1", name: "pinned-run" } },
    ]);
  });
});
