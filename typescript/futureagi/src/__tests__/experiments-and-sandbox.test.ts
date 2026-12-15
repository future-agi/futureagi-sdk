import {
  a2aSource,
  agentSource,
  Client,
  evalMetric,
  ExperimentRun,
  Experiments,
  harnessSource,
  httpSource,
  inlineMessagesSource,
  mcpToolSource,
  promptSource,
  Sandbox,
  Sandboxes,
  SandboxHibernatedError,
  SandboxNotFoundError,
  voiceSource,
  type CodeSource,
} from "../index";
import { Datasets } from "../experiments";
import { Optimizations } from "../platform/resources/optimizations";
import { APIError, NotFoundError } from "../platform";

type RawCall = { method: string; path: string; args: Record<string, unknown> };

function makeFakeClient(handler: (method: string, path: string, args: Record<string, unknown>) => unknown) {
  const calls: RawCall[] = [];
  const fakeTransport = {
    raw: async (method: string, path: string, args: Record<string, unknown> = {}) => {
      calls.push({ method, path, args });
      return handler(method, path, args);
    },
  };
  const client = {
    request: (method: string, path: string, args: Record<string, unknown> = {}) =>
      fakeTransport.raw(method, path, args),
    _transport: fakeTransport,
  } as unknown as Client;
  return { client, fakeTransport, calls };
}

describe("ExperimentRun and dataset native run options", () => {
  test("starts experiment with typed sources, waits to completion, and fetches rows/stats/download/cancel", async () => {
    const statuses = ["running", "completed"];
    const { fakeTransport } = makeFakeClient((method, path) => {
      if (method === "POST" && path === "/model-hub/experiments/v2/") {
        return {
          status: true,
          result: {
            id: "exp-ts-1",
            experiment_id: "exp-ts-1",
            run_id: "run-ts-1",
            name: "ts-eval",
            status: "running",
            dataset_id: "ds-1",
            snapshot_dataset_id: "snap-ts-1",
            experiment_type: "llm",
            workflow_id: "wf-ts-1",
          },
        };
      }
      if (method === "GET" && path === "/model-hub/experiments/v2/exp-ts-1/") {
        return { status: true, result: { id: "exp-ts-1", status: statuses.shift() ?? "completed" } };
      }
      if (method === "GET" && path === "/model-hub/experiments/v2/exp-ts-1/rows/") {
        return { status: true, result: { table: [{ row_id: "row-1" }] } };
      }
      if (method === "GET" && path === "/model-hub/experiments/v2/exp-ts-1/stats/") {
        return { status: true, result: { table_data: [{ score: 0.91 }] } };
      }
      if (method === "GET" && path === "/model-hub/experiments/v2/exp-ts-1/evaluations/ev-1/stats/") {
        return { status: true, result: { success_rate: 0.95 } };
      }
      if (method === "GET" && path === "/model-hub/experiments/v2/exp-ts-1/download/") {
        return new TextEncoder().encode("row_id,score\nrow-1,0.91\n");
      }
      if (method === "POST" && path === "/model-hub/experiments/v2/exp-ts-1/stop/") {
        return { status: true, result: { stopped: true } };
      }
      if (method === "POST" && path === "/model-hub/experiments/v2/exp-ts-1/rerun-cells/") {
        return { status: true, result: { rerun: true } };
      }
      if (method === "POST" && path === "/model-hub/experiments/v2/re-run/") {
        return { status: true, result: { experiment_id: "exp-ts-2" } };
      }
      if (method === "POST" && path === "/model-hub/experiments/v2/exp-ts-1/compare-experiments/") {
        return { status: true, result: { compared: ["exp-ts-1", "exp-ts-2"] } };
      }
      throw new Error(`Unexpected request: ${method} ${path}`);
    });

    const { Experiments } = await import("../platform/resources/experiments");
    const experiments = new Experiments(fakeTransport as never);
    const seen: string[] = [];

    const run = await experiments.run({
      name: "ts-eval",
      datasetId: "ds-1",
      sources: [
        promptSource({ promptId: "p-1", promptVersion: "pv-1", model: "gpt-4o-mini" }),
        agentSource({ agentId: "ag-1", agentVersion: "agv-1" }),
        inlineMessagesSource({ messages: [{ role: "user", content: "hi" }], model: "gpt-4o-mini" }),
      ],
      evaluations: [evalMetric({ templateId: "tpl-1", name: "accuracy", config: { mapping: {} } })],
    });

    expect(run).toBeInstanceOf(ExperimentRun);
    expect(run.experimentId).toBe("exp-ts-1");
    expect(run.runId).toBe("run-ts-1");

    await run.wait({
      timeoutMs: 5000,
      pollIntervalMs: 1,
      onPoll: (r) => seen.push(r.status),
      sleep: async () => {},
    });
    expect(seen).toEqual(["running", "completed"]);
    expect(run.isTerminal).toBe(true);

    expect((await run.rows()).table).toEqual([{ row_id: "row-1" }]);
    expect((await run.stats()).table_data).toEqual([{ score: 0.91 }]);
    expect((await run.evalStats("ev-1")).success_rate).toBe(0.95);
    expect(new TextDecoder().decode(await run.download())).toContain("row-1,0.91");
    expect((await run.rerunCells({ sourceIds: ["s1"], cells: { s1: ["row-1"] } })).rerun).toBe(true);
    expect(((await run.rerun({ name: "ts-eval-2" })) as Record<string, any>).experiment_id).toBe("exp-ts-2");
    expect((await run.compare({ compareExperimentIds: ["exp-ts-2"], evalTemplateIds: ["tpl-1"] })).compared).toEqual(["exp-ts-1", "exp-ts-2"]);
    expect((await run.cancel()).stopped).toBe(true);
    expect(run.status).toBe("stopped");
  });

  test("supports all dataset column run options and column polling", async () => {
    let colStatuses = ["running", "completed"];
    const qUuid = "11111111-1111-1111-1111-111111111111";
    const outUuid = "22222222-2222-2222-2222-222222222222";
    const { fakeTransport } = makeFakeClient((method, path, args) => {
      if (path.endsWith("/get-dataset-table/")) {
        return {
          status: true,
          result: {
            column_config: [
              { id: qUuid, name: "q", status: "completed" },
              { id: outUuid, name: "out", status: "completed" },
              { id: "col-7", name: "api_col", status: colStatuses.shift() ?? "completed", source: "api_call" },
            ],
          },
        };
      }
      return { status: true, result: { method, path, body: args.body } };
    });

    const { Datasets } = await import("../platform/resources/datasets");
    const datasets = new Datasets(fakeTransport as never);

    expect((await datasets.runPrompt("ds-1", { name: "p", model: "gpt-4o-mini", messages: [{ role: "user", content: "x" }] })).path).toBe("/model-hub/develops/add_run_prompt_column/");
    expect((await datasets.runPromptForRows("ds-1", { columnId: "col-1", rowIds: ["r-1"] })).path).toBe("/model-hub/run-prompt-for-rows/");
    expect((await datasets.runEvaluation("ds-1", { name: "ev", evalTemplateId: "tpl-1" })).path).toBe("/model-hub/develops/ds-1/add_user_eval/");

    const evalRowsRes = await datasets.evaluateRows("ds-1", { evalId: "ev-1", rowIds: ["r-1"] });
    expect(evalRowsRes.path).toBe("/model-hub/evaluate-rows/");
    expect(evalRowsRes.body).toEqual({ user_eval_metric_ids: ["ev-1"], row_ids: ["r-1"], selected_all_rows: false });

    expect((await datasets.startEvals("ds-1", { evalIds: ["ev-1"] })).path).toBe("/model-hub/develops/ds-1/start_evals_process/");
    expect((await datasets.stopEval("ds-1", "ev-1")).path).toBe("/model-hub/develops/ds-1/stop_user_eval/ev-1/");
    expect((await datasets.evalStats("ds-1")).path).toBe("/model-hub/dataset/ds-1/eval-stats/");

    const apiRes = await datasets.runApiColumn("ds-1", { columnName: "api_col", url: "https://example.invalid/hook", headers: { "X-Api": "1" } });
    expect(apiRes.path).toBe("/model-hub/datasets/ds-1/add-api-column/");
    expect((apiRes.body as any).column_name).toBe("api_col");
    expect((apiRes.body as any).config.headers).toEqual({ "X-Api": { type: "PlainText", value: "1" } });

    const vdbRes = await datasets.runVectorDbColumn("ds-1", { columnName: "vdb", vectorDbId: "v-1", queryColumn: "q" });
    expect(vdbRes.path).toBe("/model-hub/datasets/ds-1/add_vector_db_column/");
    expect((vdbRes.body as any).column_id).toBe(qUuid);

    const clsRes = await datasets.runClassifyColumn("ds-1", { columnName: "cls", inputColumn: "q", labels: ["yes", "no"], model: "gpt-4o-mini" });
    expect(clsRes.path).toBe("/model-hub/datasets/ds-1/classify-column/");
    expect((clsRes.body as any).language_model_id).toBe("gpt-4o-mini");

    const condRes = await datasets.runConditionalColumn("ds-1", { columnName: "cond", conditions: [{ if: "a==1", then: "ok" }] });
    expect(condRes.path).toBe("/model-hub/datasets/ds-1/conditional-column/");
    expect((condRes.body as any).new_column_name).toBe("cond");

    const jsonRes = await datasets.runExtractJsonColumn("ds-1", { columnName: "j", inputColumn: "out", jsonPath: "$.id" });
    expect(jsonRes.path).toBe("/model-hub/develops/ds-1/extract-json-column/");
    expect((jsonRes.body as any).column_id).toBe(outUuid);

    const entRes = await datasets.runExtractEntities("ds-1", { columnName: "e", inputColumn: "out", entities: ["ORG"] });
    expect(entRes.path).toBe("/model-hub/datasets/ds-1/extract-entities/");
    expect((entRes.body as any).column_id).toBe(outUuid);

    const codeSrc: CodeSource = { code: "return len(row['out'])", newColumnName: "py_len", concurrency: 4, timeoutS: 10 };
    const codeRes = await datasets.runCodeColumn("ds-1", codeSrc);
    expect(codeRes.path).toBe("/model-hub/datasets/ds-1/execute-code/");
    expect(codeRes.body).toEqual({ code: "return len(row['out'])", concurrency: 4, new_column_name: "py_len", timeout_s: 10 });

    await expect(datasets.rerunColumn("col-7", { datasetId: "ds-1", rowIds: ["r-1"] })).rejects.toThrow(/rowIds/);
    const rerunRes = await datasets.rerunColumn("col-7", { datasetId: "ds-1" });
    expect(rerunRes.path).toBe("/model-hub/columns/col-7/rerun-operation/");
    expect(rerunRes.body).toEqual({ operation_type: "api_call" });
    const failedRes = await datasets.rerunColumn("col-7", { operationType: "api_call", scope: "failed" });
    expect(failedRes.body).toEqual({ operation_type: "api_call", scope: "failed" });

    expect((await datasets.runOptimization("ds-1", { promptTemplateId: "pt-1", evalIds: ["ev-1"] })).path).toBe("/model-hub/optimisation/create/");
    const doptRes = await datasets.runOptimization("ds-1", { columnId: outUuid, optimizerAlgorithm: "gepa", evalIds: ["ev-1"], name: "opt-gepa" });
    expect(doptRes.path).toBe("/model-hub/dataset-optimization/");
    expect((doptRes.body as any).optimizer_algorithm).toBe("gepa");

    colStatuses = ["running", "completed"];
    const settled = await datasets.waitForColumn("ds-1", "api_col", {
      timeoutMs: 5000,
      pollIntervalMs: 1,
      sleep: async () => {},
    });
    expect(settled.id).toBe("col-7");
    expect(settled.status).toBe("completed");
  });
});

describe("Sandbox TypeScript client exports", () => {
  test("creates, connects, executes, forks, pauses, resumes, and deletes sandboxes", async () => {
    const { client, fakeTransport, calls } = makeFakeClient((method, path, args) => {
      if (method === "POST" && path === "/workspace/sandboxes") {
        expect((args.body as Record<string, unknown>).limits).toEqual({ cpus: 2, memoryMb: 4096 });
        return { sandbox: { id: "sbx-ts-1", status: "running" } };
      }
      if (method === "GET" && path === "/workspace/sandboxes/sbx-ts-1") {
        return { sandbox: { id: "sbx-ts-1", status: "running" } };
      }
      if (method === "POST" && path === "/workspace/sandboxes/sbx-ts-1/exec") {
        return { stdout: "42\n", stderr: "", exitCode: 0 };
      }
      if (method === "GET" && path === "/workspace/sandboxes/sbx-ts-1/activity") {
        return { activity: [{ event: "exec", message: "42" }], cursor: "c-2" };
      }
      if (method === "POST" && path === "/workspace/sandboxes/sbx-ts-1/snapshots") {
        return { snapshot: { id: "snap-1" } };
      }
      if (method === "POST" && path === "/workspace/sandboxes/sbx-ts-1/snapshots/snap-1/restore") {
        return { sandbox: { id: "sbx-ts-fork", status: "running" } };
      }
      if (method === "POST" && path === "/workspace/sandboxes/sbx-ts-1/hibernate") {
        return { id: "sbx-ts-1", status: "hibernated" };
      }
      if (method === "POST" && path === "/workspace/sandboxes/sbx-ts-1/resume") {
        return { id: "sbx-ts-1", status: "running" };
      }
      if (method === "GET" && path === "/workspace/sandboxes/settings") {
        return { capabilities: { templates: ["python", "node"], sizes: ["small", "medium"] } };
      }
      if (method === "DELETE" && path === "/workspace/sandboxes/sbx-ts-1") {
        return { id: "sbx-ts-1", deleted: true };
      }
      throw new Error(`Unexpected sandbox request: ${method} ${path}`);
    });

    const sb = await Sandbox.create({ template: "python", cpu: 2, memoryGb: 4, client });
    expect(sb.id).toBe("sbx-ts-1");

    const execRes = await sb.exec("node -e 'console.log(42)'");
    expect(execRes.stdout).toBe("42\n");
    expect(execRes.exitCode).toBe(0);

    const logs = await sb.logs();
    expect(logs.cursor).toBe("c-2");
    expect(logs.activity).toHaveLength(1);

    const forks = await sb.fork(undefined, { count: 1 });
    expect(forks).toHaveLength(1);
    expect(forks[0]!.id).toBe("sbx-ts-fork");

    expect((await sb.pause()).status).toBe("hibernated");
    expect((await sb.resume()).status).toBe("running");

    const catalog = await Sandbox.templates({ client });
    expect(catalog.templates).toEqual(["python", "node"]);

    const connected = await Sandbox.connect("sbx-ts-1", { client });
    expect(connected.id).toBe("sbx-ts-1");

    expect((await sb.terminate()).deleted).toBe(true);
    expect(calls.some((c) => c.method === "DELETE" && c.path === "/workspace/sandboxes/sbx-ts-1")).toBe(true);
  });

  test("maps 404 and 409 hibernated errors to typed SandboxError subclasses", async () => {
    const { client: notFoundClient } = makeFakeClient(() => {
      throw new NotFoundError("missing", 404, {});
    });
    await expect(Sandbox.connect("missing", { client: notFoundClient })).rejects.toThrow(SandboxNotFoundError);

    const { client: hibernatedClient } = makeFakeClient(() => {
      throw new APIError("sandbox is hibernated", 409, {});
    });
    const sb = new Sandbox("sbx-h", new Sandboxes(hibernatedClient));
    await expect(sb.exec("echo hi")).rejects.toThrow(SandboxHibernatedError);
  });

  test("wait() preserves distinct runId and supports all typed sources, upload batching, and matrix routes", async () => {
    let expPolls = 0;
    let optPolls = 0;
    let jobPolls = 0;
    let simPolls = 0;
    const batches: number[] = [];

    const { client, fakeTransport, calls } = makeFakeClient((method, path, args) => {
      const body = (args?.body ?? {}) as Record<string, any>;
      if (method === "POST" && path === "/model-hub/experiments/v2/") {
        return { result: { experiment_id: "exp-ts-99", run_id: "run-ts-777", status: "RUNNING" } };
      }
      if (method === "GET" && path === "/model-hub/experiments/v2/exp-ts-99/") {
        expPolls += 1;
        return { result: { id: "exp-ts-99", status: expPolls >= 2 ? "COMPLETED" : "RUNNING" } };
      }
      if (method === "GET" && path === "/model-hub/datasets/ds-1/versions/") return { result: { versions: [{ id: "dv-ts-1", version_number: 1 }] } };
      if (method === "POST" && path === "/model-hub/datasets/ds-1/trace-runs/") return { result: { trace_run_id: "tr-ts-1" } };
      if (method === "GET" && path === "/model-hub/develops/ds-1/get-dataset-table/") {
        if ((args?.query as any)?.column_config_only === "true") {
          return { result: { column_config: [{ id: "expr-ts-1", name: "len", status: "completed" }] } };
        }
        return {
          result: {
            rows: [
              { id: "r-1", cells: [{ column_id: "expr-ts-1", column_name: "len", value: 42, score: 0.95 }] },
            ],
          },
        };
      }
      if (method === "POST" && path === "/model-hub/datasets/ds-1/quick-tests/") {
        return { result: { experiment_id: "exp-qt", run_id: "run-qt", status: "STARTED" } };
      }
      if (method === "POST" && path === "/model-hub/experiments/v2/carry-over-preview/") return { result: { carried_over: 3 } };
      if (method === "PUT" && path === "/model-hub/experiments/v2/exp-ts-99/") return { result: { appended: body.append_only } };
      if (method === "POST" && path === "/model-hub/experiments/v2/exp-ts-99/runs/") {
        return { result: { experiment_id: "exp-ts-99", run_id: "child-ts-2", status: "STARTED" } };
      }
      if (method === "POST" && path === "/model-hub/experiments/v2/exp-ts-99/resume/") return { result: { status: "RUNNING" } };
      if (method === "GET" && path === "/model-hub/experiments/v2/exp-ts-99/run-control/") return { result: { state: "running" } };
      if (method === "POST" && path === "/model-hub/r4/runs/run-ts-777/control/") return { result: { action: body.action } };
      if (method === "GET" && path === "/model-hub/experiments/v2/exp-ts-99/schedule/") return { result: { frequency: "daily" } };
      if (method === "PUT" && path === "/model-hub/experiments/v2/exp-ts-99/schedule/") return { result: { frequency: body.frequency } };
      if (method === "POST" && path === "/model-hub/experiments/v2/exp-ts-99/runs/child-ts-2/record/") return { result: { recorded: true } };
      if (method === "POST" && path === "/model-hub/develops/ds-1/add_expression_column/") return { result: { column_id: "expr-ts-1" } };
      if (method === "POST" && path === "/model-hub/datasets/ds-1/compare-datasets/") return { result: { comparison_id: "cmp-ts-1" } };
      if (method === "POST" && path === "/model-hub/datasets/ds-1/compare-datasets/add-eval/") return { result: { added: true } };
      if (method === "POST" && path === "/model-hub/datasets/ds-1/compare-datasets/start-eval/") return { result: { started: true } };
      if (method === "POST" && path === "/model-hub/dataset-optimization/opt-ts-1/stop/") return { result: { stopped: true } };
      if (method === "GET" && path === "/model-hub/dataset-optimization/opt-ts-1/") {
        optPolls += 1;
        return { result: { status: optPolls >= 2 ? "completed" : "running" } };
      }
      if (method === "POST" && path === "/agent-playground/graphs/g-1/dataset/execute/") return { result: { execution_id: "gx-ts-1" } };
      if (method === "POST" && path === "/model-hub/eval-templates/t-1/dag/runs/") return { result: { dag_run_id: "dag-ts-1" } };
      if (method === "POST" && path === "/model-hub/eval-templates/t-1/remote/score-run/") return { result: { job_id: "job-ts-1" } };
      if (method === "GET" && path === "/model-hub/eval-templates/remote/jobs/job-ts-1/") {
        jobPolls += 1;
        return { result: { status: jobPolls >= 2 ? "completed" : "running" } };
      }
      if (method === "GET" && path === "/simulate/test-executions/sim-ts-1/") {
        simPolls += 1;
        return { result: { status: simPolls >= 2 ? "completed" : "running" } };
      }
      if (method === "POST" && path === "/model-hub/version-evaluations/") return { result: { id: "ve-ts-1" } };
      if (method === "GET" && path === "/model-hub/version-evaluations/ve-ts-1/") return { result: { id: "ve-ts-1", status: "completed" } };
      if (method === "GET" && path === "/model-hub/version-evaluations/ve-ts-1/verdicts/") return { result: { verdicts: [] } };
      if (method === "POST" && path === "/model-hub/version-evaluations/ve-ts-1/cancel/") return { result: { cancelled: true } };
      throw new Error(`Unexpected call: ${method} ${path}`);
    });

    const sources = [
      httpSource({ url: "https://example.invalid/chat", outputPath: "$.text", name: "http-v1" }),
      a2aSource({ cardUrl: "https://example.invalid/card.json", skillId: "qa", name: "a2a-v1" }),
      mcpToolSource({ server: "srv-1", tool: "search", arguments: { q: "{{question}}" }, name: "mcp-v1" }),
      voiceSource({ agentDefinitionId: "voice-1", scenarioId: "scen-1", name: "voice-v1" }),
      harnessSource({ harnessConfig: { cmd: "vitest" }, name: "harness-v1" }),
    ];

    const exps = new Experiments(fakeTransport as any);
    const ds = new Datasets(fakeTransport as any);

    const run = await exps.run({
      name: "ts-all-sources",
      datasetId: "ds-1",
      sources,
      evaluations: [evalMetric({ templateId: "t-1", name: "quality" })],
      rowIds: ["r-1"],
      startFromExperimentId: "exp-prev",
    });
    expect(run.experimentId).toBe("exp-ts-99");
    expect(run.runId).toBe("run-ts-777");
    await run.wait({ timeoutMs: 5000, pollIntervalMs: 1, sleep: async () => {} });
    expect(run.status).toBe("COMPLETED");
    expect(run.runId).toBe("run-ts-777");

    const createBody = (calls[0]!.args?.body ?? {}) as Record<string, any>;
    expect(createBody.prompt_config.map((s: any) => s.target_type)).toEqual([
      "http", "a2a", "mcp_tool", "http", "harness",
    ]);
    expect(createBody.prompt_config[3].http.protocol).toBe("voice");

    expect((await exps.createTraceRun("ds-1", { traceIds: ["tr-a"] })).trace_run_id).toBe("tr-ts-1");
    const qt = await exps.quickTest("ds-1", { sources: [sources[0]!], rowId: "r-1" });
    expect(qt.runId).toBe("run-qt");
    expect((await exps.carryOverPreview({ startFromExperimentId: "exp-prev", datasetId: "ds-1", sources: [sources[0]!] })).carried_over).toBe(3);
    expect(((await exps.addVariant("exp-ts-99", { sources: [sources[1]!] })) as Record<string, any>).appended).toBe(true);
    const waitedVariant = await exps.addVariant("exp-ts-99", { sources: [sources[1]!], appendOnly: true, wait: true, pollIntervalMs: 1, sleep: async () => {} });
    expect((waitedVariant as any).status).toBe("COMPLETED");
    expect((await exps.createRun("exp-ts-99", { sources: [sources[2]!] })).runId).toBe("child-ts-2");
    expect(((await exps.resume("exp-ts-99")) as Record<string, any>).status).toBe("RUNNING");
    expect(((await exps.resume("exp-ts-99", { wait: true, pollIntervalMs: 1, sleep: async () => {} })) as any).status).toBe("COMPLETED");
    expect((await exps.runControl("exp-ts-99")).state).toBe("running");
    expect((await exps.controlRun("run-ts-777", "pause")).action).toBe("pause");
    expect((await exps.getSchedule("exp-ts-99")).frequency).toBe("daily");
    expect((await exps.setSchedule("exp-ts-99", { frequency: "weekly" })).frequency).toBe("weekly");
    expect((await exps.recordRun("exp-ts-99", "child-ts-2", { items: [{ row_id: "r-1" }], scores: [] })).recorded).toBe(true);

    const exprWaited = await ds.runExpressionColumn("ds-1", { name: "len", expression: "len(output)", wait: true, pollIntervalMs: 1, sleep: async () => {} });
    expect(exprWaited.column_id).toBe("expr-ts-1");
    expect(exprWaited.status).toBe("completed");
    expect((exprWaited.rows as any[])[0].output).toBe(42);
    expect((exprWaited.rows as any[])[0].score).toBe(0.95);
    expect((await ds.compare("ds-1", { compareDatasetIds: ["ds-2"], baseColumnName: "output" })).comparison_id).toBe("cmp-ts-1");
    expect((await ds.compareAddEval("ds-1", { template_id: "t-1" })).added).toBe(true);
    expect((await ds.compareStartEval("ds-1", {})).started).toBe(true);
    expect((await ds.stopOptimization("opt-ts-1")).stopped).toBe(true);
    expect((await ds.waitForOptimization("opt-ts-1", { pollIntervalMs: 1, sleep: async () => {} })).status).toBe("completed");
    expect((await ds.runAgentGraph("g-1", { rowIds: ["r-1"] })).execution_id).toBe("gx-ts-1");
    expect((await ds.runEvalDag("t-1", { datasetId: "ds-1", mapping: { output: "output" } })).dag_run_id).toBe("dag-ts-1");
    expect((await ds.scoreRunRemote("t-1", { runId: "run-ts-777" })).job_id).toBe("job-ts-1");
    expect((await ds.waitForRemoteScoreJob("t-1", "job-ts-1", { pollIntervalMs: 1, sleep: async () => {} })).status).toBe("completed");
    expect((await ds.waitForSimulationExecution("sim-ts-1", { pollIntervalMs: 1, sleep: async () => {} })).status).toBe("completed");
    expect((await ds.createVersionEvaluation({ version_id: "v-1" })).id).toBe("ve-ts-1");
    expect((await ds.getVersionEvaluation("ve-ts-1")).status).toBe("completed");
    expect((await ds.versionEvaluationVerdicts("ve-ts-1")).verdicts).toEqual([]);
    expect((await ds.cancelVersionEvaluation("ve-ts-1")).cancelled).toBe(true);
  });
});


describe("release-aligned dataset start payloads, table pagination, and experiment routes", () => {
  it("sends release serializer keys, paginates table rows, and omits unserved routes", async () => {
    const seen: Array<{ method: string; path: string; body?: Record<string, unknown>; query?: Record<string, unknown> }> = [];
    const fakeTransport = {
      raw: async (
        method: string,
        path: string,
        opts?: { body?: Record<string, unknown>; query?: Record<string, unknown> },
      ) => {
        seen.push({ method, path, body: opts?.body, query: opts?.query });
        if (path === "/model-hub/develops/ds-1/get-dataset-table/") {
          const page = Number(opts?.query?.current_page_index ?? 0);
          if (page === 0) {
            return {
              result: {
                column_config: [{ id: "col-p", name: "gen", status: "completed" }],
                table: [{ id: "r-1", cells: [{ column_id: "col-p", value: "a", score: 1 }] }],
                metadata: { total_pages: 2, has_more: true, next_page_index: 1 },
              },
            };
          }
          return {
            result: {
              column_config: [{ id: "col-p", name: "gen", status: "completed" }],
              table: [{ id: "r-2", cells: [{ column_id: "col-p", value: "b", score: 0.5 }] }],
              metadata: { total_pages: 2, has_more: false, next_page_index: null },
            },
          };
        }
        if (path === "/model-hub/experiments/v2/exp-no-run/") {
          return { result: { id: "exp-no-run", status: "COMPLETED" } };
        }
        return { result: { column_id: "col-p" } };
      },
    } as any;

    const ds = new Datasets(fakeTransport);
    const waited = await ds.runPrompt("ds-1", {
      name: "gen",
      model: "gpt-4o-mini",
      messages: [{ role: "user", content: "hi" }],
      wait: true,
      pollIntervalMs: 1,
      sleep: async () => {},
    });
    const rp = seen.find((c) => c.path === "/model-hub/develops/add_run_prompt_column/")!;
    expect((rp.body as any).config.model).toBe("gpt-4o-mini");
    expect((rp.body as any).model).toBeUndefined();
    expect((waited.rows as any[]).map((r) => r.row_id)).toEqual(["r-1", "r-2"]);

    await ds.runPromptForRows("ds-1", { columnId: "rp-1", rowIds: ["r-1"] });
    const rpfr = seen.find((c) => c.path === "/model-hub/run-prompt-for-rows/")!;
    expect((rpfr.body as any).run_prompt_ids).toEqual(["rp-1"]);
    expect((rpfr.body as any).column_id).toBeUndefined();

    await ds.runEvaluation("ds-1", { name: "ev", evalTemplateId: "tpl-1" });
    const re = seen.find((c) => c.path === "/model-hub/develops/ds-1/add_user_eval/")!;
    expect((re.body as any).template_id).toBe("tpl-1");
    expect((re.body as any).eval_template_id).toBeUndefined();

    await ds.startEvals("ds-1", { evalIds: ["ue-1"] });
    const se = seen.find((c) => c.path === "/model-hub/develops/ds-1/start_evals_process/")!;
    expect((se.body as any).user_eval_ids).toEqual(["ue-1"]);
    expect((se.body as any).eval_ids).toBeUndefined();

    const exps = new Experiments(fakeTransport);
    const opened = await exps.open("exp-no-run");
    expect(opened.experimentId).toBe("exp-no-run");
    expect(opened.runId).toBe("");
    expect(typeof exps.uploadResults).toBe("function");
    expect(typeof exps.pairwiseJudge).toBe("function");
    expect(typeof exps.startReview).toBe("function");
    expect(typeof exps.listReviews).toBe("function");
  });
});


describe("Typed HttpSource/McpToolSource normalization and Optimizations stop/wait", () => {
  test("serializes strict HttpSource headers/body/audio and McpToolSource server config", async () => {
    let capturedBody: Record<string, any> | undefined;
    const { fakeTransport } = makeFakeClient((method, path, args) => {
      if (method === "POST" && path === "/model-hub/experiments/v2/") {
        capturedBody = args.body as Record<string, any>;
        return { result: { experiment_id: "exp-s-1", status: "STARTED" } };
      }
      throw new Error(`Unexpected ${method} ${path}`);
    });
    const exps = new Experiments(fakeTransport as any);
    await exps.run({
      name: "norm-check",
      datasetId: "ds-1",
      sources: [
        httpSource({
          url: "https://api.example.com/chat",
          headers: { Authorization: "Bearer tok" },
          bodyTemplate: { q: "{{question}}" },
          audio: { format: "wav" },
          timeoutSeconds: 20,
        }),
        mcpToolSource({ server: "https://mcp.example.com/sse", tool: "lookup" }),
      ],
      evaluations: [evalMetric({ templateId: "tpl-1", name: "acc", pinnedVersionId: "pv-1", evalType: "llm" })],
    });
    expect(capturedBody?.prompt_config[0].http.headers).toEqual([{ name: "Authorization", value: "Bearer tok" }]);
    expect(capturedBody?.prompt_config[0].http.body_template).toBe('{"q":"{{question}}"}');
    expect(capturedBody?.prompt_config[0].http.audio).toBe("text");
    expect(capturedBody?.prompt_config[0].http.timeout_seconds).toBe(20);
    expect(capturedBody?.prompt_config[1].mcp_tool.server).toEqual({ transport: "http", url: "https://mcp.example.com/sse" });
    expect(capturedBody?.user_eval_metrics[0].pinned_version_id).toBe("pv-1");
    expect(capturedBody?.user_eval_metrics[0].eval_type).toBe("llm");
  });

  test("Optimizations.stop and Optimizations.wait poll optimization status to completion", async () => {
    let calls = 0;
    const transport = {
      raw: async (method: string, path: string) => {
        expect(method).toBe("POST");
        expect(path).toBe("/model-hub/dataset-optimization/opt-1/stop/");
        return { status: true, result: { stopped: true } };
      },
      call: async () => {
        calls += 1;
        return { id: "opt-1", status: calls >= 2 ? "completed" : "running" };
      },
    };
    const opt = new Optimizations(transport as any);
    expect((await opt.stop("opt-1")).stopped).toBe(true);
    const settled = await opt.wait("opt-1", { timeoutMs: 5000, pollIntervalMs: 1, sleep: async () => {} });
    expect((settled as any).status).toBe("completed");
  });
});
