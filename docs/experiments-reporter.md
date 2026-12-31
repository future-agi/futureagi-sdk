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
