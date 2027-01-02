# Score Datasets and Traces with Code Evaluators

`client.evals.run` scores the rows of a dataset, and `client.evals.score_traces` (`scoreTraces` in TypeScript) scores traces. This page says where the inputs of a **code evaluator** come from, what the warnings mean, and which cases they cannot see.

## Python

```python
from fi.platform import Client

with Client() as client:
    result = client.evals.run(
        dataset="answers",
        eval_templates="exact_match",
        mapping={"output": "answer", "gold": "expected answer"},
        config={"params": {"strict": True}},
    )
    print(result.status)
```

## TypeScript

```ts
import { Client } from "@future-agi/sdk";

const client = new Client();
const result = await client.evals.run({
  dataset: "answers",
  evalTemplates: "exact_match",
  mapping: { output: "answer", gold: "expected answer" },
  config: { params: { strict: true } },
});
console.log(result.status);
```

A check in CI must not pass because results are missing. This one counts a row without a result as not passed, and leaves out the rows that the evaluator skipped:

```ts
const { totalRows, passed, skipped } = result.summary;
const rows = totalRows - skipped;
console.log(`${passed} of ${rows} rows passed`);
if (result.error) console.error(result.error); // names the rows without a result
if (rows === 0 || passed / rows < 0.9) process.exitCode = 1;
```

## Where a Value Comes From

The inputs of a code evaluator are the parameters of its `evaluate` (or `main`) function.

| The code takes | Without a mapping | Another value |
|---|---|---|
| An input, such as `output` or `gold` | The dataset column with its name. Without such a column the call is refused before anything runs | `mapping` names a column. `config.params` gives one value for all rows |
| A setting with a text as default, such as `reference=""` | The column with its name, with a warning. Else its default | The same |
| A setting with a number or a boolean as default, such as `limit=5` | Its default | `config.params`. A mapped column arrives as text, so `"false"` counts as true |
| A list or another object as default, such as `labels=["a"]` | As for an input. Python code gets `None`, and not the default, when a mapping leaves it out | `config.params` |
| `**kwargs` or `...rest` | Nothing, with a warning | `mapping` with each name that the code reads |
| `context["row"]` (Python) | The mapped inputs only | Take `**kwargs`, and give a `mapping` with each name that the code reads |
| `row_context` | Nothing, with a warning | `config: { run_config: { data_injection: { full_row: true } } }` hands over the whole row |

`mapping` and `config` are saved with the evaluation of the dataset, so later runs use them too. When the evaluator has settings of its own, the platform takes only their names in `config.params`.

`score_traces` and `scoreTraces` hand over only mapped values. Inputs with a name such as `output` or `input` read the span. A span has no `row_context`. Code that reads `span_context` gets it with `config: { run_config: { data_injection: { span_context: true } } }`, and `trace_context` with `trace_context: true` there. They can lack the input and output of the span, so map those.

## Warnings

A run that completes can still have scored something else than you meant. Each time an input or a setting that the code reads did not get a value, or not the value in the code, there is one warning that names it and says what to pass. Python uses `warnings.warn`, TypeScript `console.warn`. Read them before you use the scores.

## Rows without a Result

A run of `client.evals.run` that breaks for every row, that somebody stops, or that does not end in time, has no rows. `error` in its result says why.

When an evaluation broke for some rows, `status` is `partial`. The result has all rows, and `error` names those without a result. When no row has a verdict and at least one has no result, for example with an evaluator that gives choices without scores, `status` is `failed`; the rows and their `results` are there. A row without a result has not passed and has not failed: `passed` and the score are `None` (`null` in TypeScript).

| Cell of the evaluation on the platform | `passed` | Score | Counts as |
|---|---|---|---|
| `Passed`, or a score from the pass threshold on | `True` | 1, or the score | `passed` |
| `Failed`, or a score below the pass threshold | `False` | 0, or the score | `failed` |
| `N/A`: the evaluator skipped the row | `None` | `None` | `skipped` |
| Broken or stopped, also with the value of an earlier run | `None` | `None`, with a text in `errors` | `no_result` |
| Still running, also with the value of an earlier run | `None` | `None`, with a text in `errors` | `no_result` |
| Empty or not there | `None` | `None`, with a text in `errors` | `no_result` |
| A number outside 0 to 1, or another text | `None` | `None`, with a text in `errors`; `results` has the value | `no_result` |

A row with several evaluations failed when one of them failed. Else it has no result when one of them has none.

| In the summary | Rows |
|---|---|
| `passed` | Passed every evaluation that judged them |
| `failed` | Failed an evaluation |
| `no_result` (`noResult`) | An evaluation broke, was stopped, or gave no score from 0 to 1 |
| `skipped` | Every evaluator answered "N/A" |
| `pass_rate` (`passRate`) | `passed / (passed + failed)`, or `None` (`null`) when nothing was judged |

The pass rate does not show rows without a result, so a check of your own must look at `status` too. `futureagi-py evals run` counts them against `--fail-under`, and leaves out skipped rows.

## One Name, Two Evaluators

A name in `eval_templates` (`evalTemplates`) can be the one of an evaluation that is attached to the dataset, or of an evaluator. When the attached evaluation uses another evaluator than the one with exactly this name, for example after a rename, the call is refused before anything runs, and the error says how to run either.

## Known Limits

The inputs are read from the text of the code; the code is not run for it. A score can be wrong without a warning in these cases:

- **A score above 1 or below 0.** The platform stores a score above 1 as 1, which passes, and one below 0 as 0. An evaluator that returns 70 for 70 % passes every row: return 0.7.
- **The mapping leaves something out on purpose, or by mistake.** When the call has a `mapping`, an input whose default is `None` or `null` counts as left out on purpose. The same holds for names that the code reads from `**kwargs` or `...rest` in a way that cannot be read, for example when it hands them on to another function. Map every input that the score needs.
- **Several things change at once.** The evaluation was attached earlier, its evaluator has new code, that code cannot be read (for example `evaluate = score`, a lambda or a decorator), and a column that it needs is missing or not mapped. There is a warning that inputs may be missing, but it cannot name them. Pass `mapping` again after such a change.
- **The code catches the missing value itself.** Code such as `kwargs.get("limit", 5)` or `rest.limit ?? 5` runs with its own default when nothing has that name. There is a warning when the dataset has a column with that name and the call has no `mapping`, and when an earlier version of the evaluator had a setting with that name, whose default the platform still hands over.
- **A cell holds something else than its name says.** Cells arrive as text, and an empty cell as `None` or `null`. The content of a column is not checked.
- **A value that was chosen earlier.** A value from `config.params` of an earlier call, or from the app, stays with the evaluation until another one replaces it. When it is equal to a default of the evaluator, it cannot be told apart from a stored default.
- **Code that another person changes during a run.** The inputs are read before the run starts.
- **A column ID that does not exist, in a saved mapping.** Only the call that gives the `mapping` has a warning for it, and later calls that use the saved mapping do not.
- **Settings in `Dataset.add_evaluation` (`Dataset.addEvaluation` in TypeScript).** For your own evaluators, this method does not use the settings in its `config`. Use `client.evals.run` with `config.params`. It also does not follow a setting such as `limit=3` that became `limit=None` in a newer version of the evaluator: the old default is used, as in earlier releases.
- **The same warning again.** Python shows it once for each line of code that calls, unless you change the filter of `warnings`.
- **Two programs that run one evaluation at the same time with other settings.** The settings are saved with the evaluation, so both can read the scores of the later one.
- **A composite evaluator without a mapping.** The inputs of its evaluators are not read from their code: they run without a value, and there is no warning. Pass `mapping` with each input that they take.
- **A composite evaluator with a child that failed.** Its score is made of the other children.
- **A span attribute that does not exist.** For traces, a misspelt path in `mapping`, such as `output.valu`, gives the code no value. The names of the attributes are not checked.
- **The session of a trace.** The platform does not hand over `session_context`, also when `data_injection` asks for it. There is a warning when the code reads it.

To be sure of a score, pass `mapping` with every input and `config.params` with every setting, and look at one row of the result first.
