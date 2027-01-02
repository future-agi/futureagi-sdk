import { Dataset } from "../datasets/dataset";
import { ModelTypes } from "../datasets/types";
import { DatasetError, DatasetValidationError } from "../utils/errors";
import { HttpMethod } from "../api/types";

const OPTIMIZATION_SERIALIZER_FIELDS = new Set([
    "name",
    "column_id",
    "optimize_type",
    "user_eval_template_ids",
    "dataset_id",
    "model_config",
    "messages",
    "user_eval_template_mapping",
]);

describe("Dataset.addOptimization contract", () => {
    function makeDataset(): Dataset {
        return new Dataset({
            datasetConfig: {
                id: "ds-123",
                name: "support-prompts",
                model_type: ModelTypes.GENERATIVE_LLM,
            },
            fiApiKey: "synthetic-api-key",
            fiSecretKey: "synthetic-secret-key",
            fiBaseUrl: "https://api.futureagi.test",
        });
    }

    test("posts exact OptimizationDatasetSerializer fields and rejects legacy field names", async () => {
        const ds = makeDataset();
        const calls: Array<{ method: string; url: string; params?: any; json?: any }> = [];

        jest.spyOn(ds, "getColumnId").mockResolvedValue("col-prompt-1");
        jest.spyOn(ds, "request").mockImplementation(async (config: any) => {
            calls.push({
                method: config.method,
                url: config.url,
                params: config.params,
                json: config.json,
            });
            if (config.url.endsWith("/model-hub/metrics/by-column/")) {
                return { result: [{ id: "eval-1" }, { id: "eval-2" }] };
            }
            if (config.url.endsWith("/model-hub/optimisation/create/")) {
                return { status: true, result: { id: "opt-1" } };
            }
            throw new Error(`Unexpected URL: ${config.url}`);
        });

        await ds.addOptimization({
            optimizationName: "prompt-opt-v1",
            promptColumnName: "prompt",
            optimizeType: "HYBRID",
            modelConfig: { model: "gpt-4o-mini" },
        });

        expect(calls).toHaveLength(2);
        expect(calls[0]).toEqual({
            method: HttpMethod.GET,
            url: "https://api.futureagi.test/model-hub/metrics/by-column/",
            params: { column_id: "col-prompt-1" },
            json: undefined,
        });

        const postCall = calls[1];
        expect(postCall.method).toBe(HttpMethod.POST);
        expect(postCall.url).toBe("https://api.futureagi.test/model-hub/optimisation/create/");
        expect(Object.keys(postCall.json).sort()).toEqual(
            Array.from(OPTIMIZATION_SERIALIZER_FIELDS).sort()
        );
        expect(postCall.json).not.toHaveProperty("optimization_name");
        expect(postCall.json).not.toHaveProperty("prompt_column_name");
        expect(postCall.json).toEqual({
            name: "prompt-opt-v1",
            column_id: "col-prompt-1",
            optimize_type: "HYBRID",
            user_eval_template_ids: ["eval-1", "eval-2"],
            dataset_id: "ds-123",
            model_config: { model: "gpt-4o-mini" },
            messages: [],
            user_eval_template_mapping: { "eval-1": "eval-1", "eval-2": "eval-2" },
        });
    });

    test("falls back to getEvalStats when metrics/by-column fails", async () => {
        const ds = makeDataset();
        let postedBody: Record<string, any> | undefined;

        jest.spyOn(ds, "getColumnId").mockResolvedValue("col-prompt-2");
        jest.spyOn(ds, "getEvalStats").mockResolvedValue([
            { id: "template-1", result: [{ id: "eval-fallback" }] },
        ]);
        jest.spyOn(ds, "request").mockImplementation(async (config: any) => {
            if (config.url.endsWith("/model-hub/metrics/by-column/")) {
                throw new Error("metrics endpoint unavailable");
            }
            if (config.url.endsWith("/model-hub/optimisation/create/")) {
                postedBody = config.json;
                return { status: true };
            }
            throw new Error(`Unexpected URL: ${config.url}`);
        });

        await ds.addOptimization({
            optimizationName: "fallback-opt",
            promptColumnName: "prompt",
        });

        expect(postedBody).toEqual({
            name: "fallback-opt",
            column_id: "col-prompt-2",
            optimize_type: "PROMPT_TEMPLATE",
            user_eval_template_ids: ["eval-fallback"],
            dataset_id: "ds-123",
            model_config: {},
            messages: [],
            user_eval_template_mapping: { "eval-fallback": "eval-fallback" },
        });
    });

    test("one evaluation id on its own is used, not replaced by those of the column", async () => {
        const ds = makeDataset();
        jest.spyOn(ds, "getColumnId").mockResolvedValue("col-prompt-1");
        const request = jest.spyOn(ds, "request").mockResolvedValue({ result: [{ id: "eval-of-the-column" }] });
        const options = { optimizationName: "one", promptColumnName: "prompt", userEvalTemplateIds: "eval-1" as any };
        await ds.addOptimization(options);
        expect(request).toHaveBeenCalledTimes(1);
        expect(request.mock.calls[0][0].json).toMatchObject({ user_eval_template_ids: ["eval-1"] });
    });

    test("validates optimizeType and missing evaluations", async () => {
        const ds = makeDataset();
        await expect(
            ds.addOptimization({
                optimizationName: "bad-type",
                promptColumnName: "prompt",
                optimizeType: "INVALID_MODE",
            })
        ).rejects.toBeInstanceOf(DatasetValidationError);

        jest.spyOn(ds, "getColumnId").mockResolvedValue("col-prompt-3");
        jest.spyOn(ds, "getEvalStats").mockResolvedValue({ result: [] });
        jest.spyOn(ds, "request").mockResolvedValue({ result: [] });
        await expect(
            ds.addOptimization({
                optimizationName: "no-evals",
                promptColumnName: "prompt",
            })
        ).rejects.toBeInstanceOf(DatasetError);
    });
});
