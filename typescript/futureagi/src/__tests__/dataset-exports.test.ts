import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import {
  Dataset,
  DataTypeChoices,
  DatasetTableUtils,
  ModelTypes,
  SourceChoices,
  createCell,
  createColumn,
  createRow,
  type DatasetConfig,
  type DatasetTable,
} from "../index";

describe("package root dataset exports", () => {
  test("exports ModelTypes alongside Dataset and DataTypeChoices from the package root", () => {
    expect(Dataset).toBeDefined();
    expect(DataTypeChoices.TEXT).toBe("text");
    expect(SourceChoices.OTHERS).toBe("OTHERS");
    expect(ModelTypes).toBeDefined();
    expect(ModelTypes.GENERATIVE_LLM).toBe("GenerativeLLM");
    expect(ModelTypes.GENERATIVE_IMAGE).toBe("GenerativeImage");
    expect(createColumn).toBeInstanceOf(Function);
    expect(createRow).toBeInstanceOf(Function);
    expect(createCell).toBeInstanceOf(Function);
  });

  test("supports create-dataset snippet config using root-exported ModelTypes", () => {
    const config: DatasetConfig = {
      name: "support-evals",
      model_type: ModelTypes.GENERATIVE_LLM,
    };
    expect(config.model_type).toBe("GenerativeLLM");
  });

  test.each(["json", "jsonl"] as const)(
    "Dataset.download writes JSON and ARRAY string cells as real JSON values in .%s",
    async (fmt) => {
      const ds = new Dataset({
        fiApiKey: "k",
        fiSecretKey: "s",
        fiBaseUrl: "http://127.0.0.1:9",
        datasetConfig: { id: "ds-json-1", name: "json-ds" },
      });
      const mockTable: DatasetTable = {
        id: "ds-json-1",
        columns: [
          { id: "c-json", name: "meta", data_type: DataTypeChoices.JSON },
          { id: "c-arr", name: "tags", data_type: DataTypeChoices.ARRAY },
          { id: "c-txt", name: "note", data_type: DataTypeChoices.TEXT },
        ],
        rows: [
          {
            id: "r-1",
            order: 0,
            cells: [
              createCell({
                column_id: "c-json",
                row_id: "r-1",
                value: '{"msg":"it\'s working","count":3}',
              }),
              createCell({
                column_id: "c-arr",
                row_id: "r-1",
                value: '["it\'s","fine"]',
              }),
              createCell({
                column_id: "c-txt",
                row_id: "r-1",
                value: '{"keep":"string"}',
              }),
            ],
          },
        ],
        metadata: { has_more: false, total_pages: 1 },
      };
      jest.spyOn(ds as unknown as { request: () => Promise<DatasetTable> }, "request").mockResolvedValue(mockTable);

      const outFile = path.join(os.tmpdir(), `fi-ts-ds-dl-${Date.now()}-${fmt}.${fmt}`);
      try {
        await ds.download(outFile, false, fmt);
        const raw = fs.readFileSync(outFile, "utf8");
        const parsed =
          fmt === "json"
            ? JSON.parse(raw)
            : raw
                .trim()
                .split("\n")
                .map((line) => JSON.parse(line));
        expect(parsed).toEqual([
          {
            meta: { msg: "it's working", count: 3 },
            tags: ["it's", "fine"],
            note: '{"keep":"string"}',
          },
        ]);
        expect(DatasetTableUtils.toRecords(mockTable)).toEqual(parsed);
      } finally {
        if (fs.existsSync(outFile)) fs.unlinkSync(outFile);
      }
    },
  );
});
