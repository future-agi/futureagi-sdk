# Experiment Test Reporters & Dry-Run Mode

Both the Python (`futureagi`) and TypeScript (`@future-agi/sdk`) SDKs ship built-in experiment test reporters and dry-run/preview controls so teams can capture structured experiment runs directly from automated test suites without unintended server-side mutations.

## TypeScript Dry-Run / Preview Mode

When calling `Experiments.createTraceRun`, `Experiments.run`, or `runExperiment`, pass `preview: true`, `dryRun: true`, or `noUpload: true` to short-circuit before any export or run-creation `POST` request:

```ts
import { Experiments, promptSource, evalMetric } from "@future-agi/sdk/experiments";

// Preview trace-run without issuing a POST to /model-hub/datasets/{id}/trace-runs/
const tracePreview = await client.experiments.createTraceRun("ds-1", {
  datasetVersionId: "ver-1",
  preview: true,
});
// tracePreview => { preview: true, dry_run: true, uploaded: false, endpoint: ..., payload: ... }

// Dry-run experiment without issuing a POST to /model-hub/experiments/v2/
const runPreview = await client.experiments.run({
  name: "staging-check",
  datasetId: "ds-1",
  sources: [promptSource({ promptId: "p-1", promptVersion: "v1", model: "gpt-4o-mini" })],
  evaluations: [evalMetric({ templateId: "tpl-1", name: "accuracy" })],
  dryRun: true,
});
// runPreview.status === "PREVIEW", runPreview.raw.uploaded === false
```

Normal invocations (without `preview`, `dryRun`, or `noUpload`) retain the standard `POST` behavior.

`summary.passed` of `runExperiment` is the answer of its gate: `true` or `false` with `failUnder` or `maxErrorRate`. Without them it is `null`, because no gate was set, and `false` only when a task failed, or an evaluator threw or gave no score. The verdict of each row is in `rows[i].scores`.

What the task returns is the output of the row. `runExperiment`, and `run_local` and `python -m fi.experiments run` in Python, read it like this:

| The task returns | The row |
|---|---|
| An `Error`, in Python an exception, also as a value | failed, as when it threw |
| An `error` that is not empty | failed, with this text |
| A `status` such as `failed`, `cancelled`, `timed_out`, `incomplete`, `running`, `in_progress`, `queued` or `not_started` beside its `output` (in Python also `result` or `response`) | failed |
| The status `completed` | completed, also with an `error` |
| The status `skipped` beside its output | Python: skipped. `runExperiment` has no skipped rows and judges it |
| A `status` without an output or an error, such as `{"status": "pending", "order_id": 5}`, or another word, such as `archived` | an answer, judged as usual |

Upper and lower case, blanks, `_` and `-` in a status make no difference. An empty error is no error: `null`, `None`, `false`, 0, `NaN`, a blank text, an empty list or an empty object. In Python only a dict is read like this; a dataclass or a model is an answer as it is. Do not return the `error` or `status` of the input row beside the output: it would be read as the one of the result.

The text of the error is in `rows[i].error`, no evaluator runs on a failed row, and an upload stores it as failed.

## Python `pytest` Experiment Reporter

The `pytest` reporter plugin is strictly opt-in and is not auto-loaded when `futureagi` is installed. Enable it explicitly with `-p fi.experiments.reporter` (or add `pytest_plugins = ["fi.experiments.reporter"]` in your `conftest.py`), and pass `--fi-experiment-report` to write a report:

```bash
pytest -p fi.experiments.reporter --fi-experiment-report=reports/experiment.json --fi-experiment-name="qa-suite"
```

Attach inputs, outputs, expected values, and scores from inside any test via the `experiment_record` fixture:

```python
def test_math_answer(experiment_record):
    question = "2 + 2"
    answer = "4"
    experiment_record(
        row_id="row-1",
        inputs={"question": question},
        output=answer,
        expected="4",
        scores={"exact_match": 1.0},
    )
    assert answer == "4"
```

You can also use `ExperimentTestReporter` or `PytestExperimentReporter` directly from `fi.experiments` to build JSON reports or convert records via `report.to_upload_items()`.

## TypeScript Vitest & Jest Experiment Reporters

Import reporters from `@future-agi/sdk/experiments/reporter` (or `@future-agi/sdk/experiments`):

```ts
import {
  VitestExperimentReporter,
  JestExperimentReporter,
  recordExperimentResult,
} from "@future-agi/sdk/experiments/reporter";

// Inside a test case (Vitest or Jest)
recordExperimentResult("math.spec.ts::math > adds", {
  rowId: "123e4567-e89b-12d3-a456-426614174001",
  inputs: { a: 2, b: 2 },
  output: 4,
  expected: 4,
  scores: { exact: 1.0 },
});
```

Configure `VitestExperimentReporter` in `vitest.config.ts` or `JestExperimentReporter` in `jest.config.js` with `outputFile`, `name`, `dryRun`, or `upload` + `client` + `datasetId`. An upload attaches each result to a dataset row, so it needs the platform row UUID of every test that was not skipped as its `rowId`. Each report preserves test identity (`testId`, `rowId`, `name`), `inputs`, `output`, `expected`, `scores`, per-test provenance (`framework`, `suite`, `file`, `line`, `timestamp`), and run-level provenance (`runId`, `framework`, `runtime`, `runtimeVersion`, `cwd`, `startedAt`, `finishedAt`, `durationMs`, optional `gitSha`/`gitBranch`).

## Scores on the platform

Scores of your own code stay on your side: in the report, or in the result of `runExperiment`. An upload by a reporter, `run_local`, or `runExperiment` sends the outputs without them, and `upload_results` / `uploadResults` refuse rows with `score`, `scores`, or `passed`.

To score uploaded rows on the platform, use an evaluation of the dataset. Name its ID in the upload that creates the run, so that it is bound to the run, and then start it. The ID is the one of the evaluation on the dataset, not of the evaluator template: list the evaluations with `eval_type="user"`.

```python
evaluations = client.datasets.evals.list(DATASET_ID, eval_type="user").evals
EVALUATION_ID = evaluations[0]["id"]

uploaded = client.experiments.upload_results(
    [{"row_id": ROW_ID, "output": "4"}], dataset_id=DATASET_ID, evaluator_metric_ids=[EVALUATION_ID]
)
run = client.experiments.get_external_run(uploaded["run_id"])
scored = client.experiments.evaluate_external_run(
    uploaded["run_id"],
    evaluator_metric_id=EVALUATION_ID,
    evaluator_version_id=run["evaluator_bindings"][0]["evaluator_version_id"],
    mapping={"output": "output"},
)
```

```ts
const { evals }: any = await client.datasets.evals.list(DATASET_ID, { eval_type: "user" });
const EVALUATION_ID = evals[0].id;

const uploaded: any = await client.experiments.uploadResults([{ row_id: ROW_ID, output: "4" }], {
  datasetId: DATASET_ID,
  evaluatorMetricIds: [EVALUATION_ID],
});
const run: any = await client.experiments.getExternalRun(uploaded.run_id);
const scored = await client.experiments.evaluateExternalRun(uploaded.run_id, {
  evaluatorMetricId: EVALUATION_ID,
  evaluatorVersionId: run.evaluator_bindings[0].evaluator_version_id,
  mapping: { output: "output" },
});
```

The scores are in a run of their own, `scored`. `mapping` gives each input of the evaluator a path that starts with `input`, `expected`, or `output`.

To send a score that you already have, add it to the row as `score_refs`, for an evaluation that is bound to the run in the same way: `{"metric_id": EVALUATION_ID, "evaluator_version_id": VERSION_ID, "status": "assessed", "value": 0.75}`. For an evaluation that is not bound to the run the server answers 409.
