// A code evaluator is never scored on empty inputs without a word: evals.run and evals.scoreTraces read its inputs
// from its code. The cases are those of the Python client.

import { Client } from "../client";
import { codeInputs } from "../eval-inputs";
import { EvalRunError, ScoreTracesError } from "../index";

type Json = Record<string, unknown>;

const DATASET = "11111111-1111-4111-8111-111111111111";
const PROJECT = "22222222-2222-4222-8222-222222222222";
const TRACE = "0af76519-16cd-43dd-8448-eb211c80319c";

const BOTH = "def evaluate(output=None, expected=None, **kwargs):\n    return output == expected\n";
const POSITIONAL = "def evaluate(output, expected):\n    return output == expected\n";
const OPTIONAL = "def evaluate(output, expected=None, max_words=100):\n    return bool(output)\n";
const ANY_NAME = "def evaluate(**kwargs):\n    return bool(kwargs)\n";
const WHOLE_ROW = { run_config: { data_injection: { full_row: true } } };

let warn: jest.SpyInstance;
beforeEach(() => {
  warn = jest.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(() => warn.mockRestore());
const warnings = () => warn.mock.calls.map(([message]) => message as string);

interface Setup {
  columns?: string[];
  language?: string;
  /** The config of the evaluation when it is attached already. */
  attached?: Json;
  template?: Json;
  versions?: Json[];
}

/** A dataset with the columns `output` and `answer` (or others) and one evaluator, `quality`. */
function server(code: string | null, { columns = ["output", "answer"], language = "python", attached, template, versions = [] }: Setup = {}) {
  const metrics: Json[] = attached ? [{ id: "metric", name: "quality", template_id: "template", config: attached }] : [];
  const changes: Array<[string, Json]> = [];
  const detail = { id: "template", required_keys: [], config: { required_keys: [] }, code, code_language: language, version_count: 1, ...template };
  const answer = (path: string, body: Json): unknown => {
    if (path.endsWith("/get_evals_list/")) return { evals: metrics };
    if (path.endsWith("/eval-templates/list/")) return { items: [{ name: "quality", id: "template", owner: "user" }] };
    if (path.endsWith("/detail/")) return detail;
    if (path.endsWith("/versions/")) return { template_id: "template", versions };
    if (path.endsWith("/get-dataset-table/")) return { column_config: columns.map((name) => ({ id: `${name}-id`, name })) };
    changes.push([path.split("/")[4], body]);
    if (path.endsWith("/add_user_eval/")) metrics.push({ ...body, id: "metric" });
    return "success";
  };
  const client = new Client({
    apiKey: "k", secretKey: "s", baseUrl: "https://backend.test", maxRetries: 0,
    fetch: async (url, init) =>
      new Response(JSON.stringify({ status: true, result: answer(new URL(url).pathname, init.body ? JSON.parse(String(init.body)) : {}) }), {
        headers: { "content-type": "application/json" },
      }),
  });
  /** Starts the evaluator and returns the config that reached the server, or undefined when none was sent. */
  const run = async (params: Json = {}): Promise<unknown> => {
    changes.length = 0;
    await client.evals.run({ dataset: DATASET, evalTemplates: "quality", wait: false, ...params });
    expect(changes[changes.length - 1][0]).toBe("start_evals_process");
    return changes.find(([step]) => step !== "start_evals_process")?.[1].config;
  };
  return { run, changes };
}

describe("evals.run", () => {
  test.each([
    [BOTH, "python"],
    [POSITIONAL, "python"],
    ["def main(output, expected):\n    return output == expected\n", "python"],
    ["function evaluate({ output, expected, limit = 3, ...rest }) { return output === expected; }", "javascript"],
  ])("an input without a column stops the run before any change: %j", async (code, language) => {
    for (const attached of [undefined, { mapping: {} }]) {
      const { run, changes } = server(code, { language, attached });
      const error: any = await run().catch((e) => e);
      expect(error).toBeInstanceOf(EvalRunError);
      expect(error.message).toContain("'quality' needs a value for 'expected',");
      expect(error.message).toContain("Columns: 'output', 'answer'.");
      expect(changes).toEqual([]);
    }
  });

  test.each([BOTH, POSITIONAL])("a code evaluator gets the columns with its input names: %j", async (code) => {
    for (const attached of [undefined, { mapping: {}, reason_column: true }]) {
      const { run } = server(code, { columns: ["output", "expected", "other"], attached });
      expect(await run()).toEqual({ ...attached, mapping: { output: "output-id", expected: "expected-id" } });
      // The second run finds the evaluator with that mapping and leaves it as it is.
      if (!attached) expect(await run()).toBeUndefined();
    }
    expect(warnings()).toEqual([]);
  });

  test.each([
    [BOTH, { output: "output", expected: "answer" }, { output: "output-id", expected: "answer-id" }],
    [BOTH, { output: "answer-id" }, { output: "answer-id" }],
    [OPTIONAL, { output: "answer" }, { output: "answer-id" }],
    [ANY_NAME, { text: "answer" }, { text: "answer-id" }],
    [ANY_NAME, {}, {}],
    // An input that must have a value may come from the column with its name.
    [POSITIONAL, { expected: "answer" }, { expected: "answer-id", output: "output-id" }],
  ])("a mapping may leave out an optional input: %j %j", async (code, mapping, sent) => {
    expect(await server(code).run({ mapping })).toEqual({ mapping: sent });
    expect(await server(code).run({ config: { mapping, reason_column: true } })).toEqual({ mapping: sent, reason_column: true });
    expect(warnings()).toEqual([]);
  });

  test.each([
    [{ output: "answer" }, "needs a value for 'expected'"],
    [{ output: "answer", expected: "nope" }, "no column 'nope'"],
    [{ output: "answer", expected: "" }, "mapping.expected must be"],
  ])("a mapping that leaves an input without a value is refused: %j", async (mapping, message) => {
    const { run, changes } = server(POSITIONAL);
    await expect(run({ mapping })).rejects.toThrow(message);
    expect(changes).toEqual([]);
  });

  test("a mapping replaces that of an evaluation that is attached already", async () => {
    const attached = { mapping: { output: "output-id", expected: "old-id" } };
    const { run, changes } = server(POSITIONAL, { attached });
    expect(await run({ mapping: { output: "output", expected: "answer" } })).toEqual({ mapping: { output: "output-id", expected: "answer-id" } });
    expect(changes[0]).toEqual(["edit_and_run_user_eval", expect.objectContaining({ name: "quality", template_id: "template", run: false })]);
    expect(await server(POSITIONAL, { attached }).run()).toBeUndefined();
  });

  test.each([
    ["def evaluate():\n    return True\n", "python"],
    ["def evaluate(limit=3, strict=True, context=None):\n    return True\n", "python"],
    ["def evaluate(**kwargs):\n    return True\n", "python"],
    ["function evaluate() { return true; }", "javascript"],
  ])("an evaluator without inputs runs: %j", async (code, language) => {
    expect(await server(code, { language }).run()).toEqual({ mapping: {} });
    expect(warnings()).toEqual([]);
  });

  test.each([
    ANY_NAME,
    "evaluate = lambda output: output\n",
    "def evaluate(:\n",
    "import functools\n@functools.cache\ndef evaluate(output):\n    return True\n",
  ])("an evaluator with unknown inputs runs with a warning: %j", async (code) => {
    expect(await server(code).run()).toEqual({ mapping: {} });
    expect(await server(code, { attached: { mapping: {} } }).run()).toBeUndefined();
    expect(warnings()).toEqual(Array(2).fill(expect.stringContaining("'quality' cannot be read from its code")));
  });

  test("an evaluator that gets the whole row needs no mapping", async () => {
    for (const [code, mapping] of [[BOTH, { output: "output-id" }], [ANY_NAME, {}]] as const) {
      expect(await server(code).run({ config: WHOLE_ROW })).toEqual({ ...WHOLE_ROW, mapping });
      expect(await server(code, { template: { config: { data_injection: { full_row: true } } } }).run()).toEqual({ mapping });
    }
    expect(warnings()).toEqual([]);
  });

  test("the inputs are those of the version that runs", async () => {
    const versions = [
      { id: "v2", version_number: 2, is_default: false, config_snapshot: { code: POSITIONAL } },
      { id: "v1", version_number: 1, is_default: true, config_snapshot: { code: OPTIONAL, language: "python" } },
    ];
    const { run } = server(POSITIONAL, { template: { version_count: 2 }, versions });
    expect(await run({ mapping: { output: "output" } })).toEqual({ mapping: { output: "output-id" } });
  });

  test("only a system evaluator certainly needs its declared keys", async () => {
    const template = { required_keys: ["output", "question", "hint"], config: { optional_keys: ["hint"] } };
    const mapping = { output: "answer" };
    const system = server(null, { template: { ...template, owner: "system" } });
    await expect(system.run({ mapping })).rejects.toThrow("needs a value for 'question',");
    expect(system.changes).toEqual([]);

    // The prompt of a user may handle a missing variable, and the server runs it.
    const own = server(null, { template: { ...template, owner: "user" } });
    expect(await own.run({ mapping })).toEqual({ mapping: { output: "answer-id" } });
    expect(warnings()).toEqual([expect.stringContaining("without a value for 'question'.")]);
  });

  test("a JavaScript input that is left out gives a warning", async () => {
    const { run } = server("function evaluate({ output, expected, note = null }) { return true; }", { language: "javascript" });
    expect(await run({ mapping: { output: "answer" } })).toEqual({ mapping: { output: "answer-id" } });
    expect(warnings()).toEqual([expect.stringContaining("without a value for 'expected'. Add")]);
  });
});

describe("evals.scoreTraces", () => {
  const OUTPUT = { output: "output.value" };
  const IN_AND_OUT = { output: "output.value", input: "input.value" };
  const score = async (code: string, params: Json, detailStatus = 200) => {
    const created: Json[] = [];
    const posts: string[] = [];
    const client = new Client({
      apiKey: "k", secretKey: "s", baseUrl: "https://backend.test", maxRetries: 0,
      fetch: async (url, init) => {
        const path = new URL(url).pathname;
        const reply = (result: unknown, status = 200) =>
          new Response(JSON.stringify({ status: true, result }), { status, headers: { "content-type": "application/json" } });
        if (path.endsWith("/eval-templates/list/")) return reply({ items: [{ id: "template", name: "quality", owner: "user" }] });
        if (path.endsWith("/detail/")) return reply({ id: "template", required_keys: [], code, code_language: "python" }, detailStatus);
        if (init.method === "POST") posts.push(path);
        if (path === "/tracer/custom-eval-config/" && init.method === "POST") {
          created.push(JSON.parse(String(init.body)));
          return reply({ id: "config" });
        }
        if (path === "/tracer/custom-eval-config/") {
          return new Response(JSON.stringify({ count: 0, next: null, results: [], total_pages: 1, current_page: 1 }), {
            headers: { "content-type": "application/json" },
          });
        }
        if (path === "/tracer/eval-task/") return reply({ id: "task" });
        return reply({ observation_spans: [{ observation_span: { id: "span" }, eval_scores: [] }] });
      },
    });
    const call = { project: PROJECT, traceIds: [TRACE], evalTemplate: "quality", wait: false as const, ...params };
    const error = await client.evals.scoreTraces(call).then(() => undefined, (e) => e);
    return { error, posts, mapping: created[0]?.mapping };
  };

  test.each([
    ["def evaluate(output=None, input=None, limit=3, **kwargs): ...", {}, IN_AND_OUT, null],
    ["def evaluate(): ...", {}, {}, null],
    ["def evaluate(output, reference): ...", { mapping: OUTPUT, config: { run_config: { data_injection: { span_context: true } } } }, OUTPUT, null],
    ["def evaluate(output, reference=None): ...", {}, OUTPUT, "without a value for 'reference'"],
    ["def evaluate(output, reference=None): ...", { mapping: OUTPUT }, OUTPUT, null],
    ["def evaluate(**kwargs): return kwargs", {}, {}, "cannot be read from its code"],
    ["def evaluate(**kwargs): return kwargs", { mapping: OUTPUT }, OUTPUT, null],
    ["def evaluate(:", { mapping: OUTPUT }, OUTPUT, null],
  ])("%j with %j", async (code, params, mapping, warning) => {
    const scored = await score(code, params);
    expect(scored.error).toBeUndefined();
    expect(scored.mapping).toEqual(mapping);
    expect(warnings()).toEqual(warning ? [expect.stringContaining(warning)] : []);
  });

  test.each([{}, { mapping: OUTPUT }])("an input without a value is refused before anything is created: %j", async (params) => {
    const { error, posts } = await score("def evaluate(output, reference): ...", params);
    expect(error).toBeInstanceOf(ScoreTracesError);
    expect(error.message).toContain("needs a value for 'reference'");
    expect(posts).toEqual([]);
  });

  test("a mapping that cannot be checked is used as it is", async () => {
    expect((await score(POSITIONAL, { mapping: OUTPUT }, 403)).mapping).toEqual(OUTPUT);
    expect(warnings()).toEqual([expect.stringContaining("could not be checked")]);
  });
});

test.each([
  ['def evaluate(output: Annotated[str, Field(default=None)], b: "x, y" = None, *, c): ...', ["output", "b", "c"], ["output", "c"]],
  ["async def evaluate(\n    output,  # the answer, or (nothing\n    expected,\n    key=lambda a, b: a,\n    mode='a, b)',\n): ...", ["output", "expected", "key"], ["output", "expected"]],
  ['"""\ndef evaluate(wrong): ...\n"""\ndef helper(x): ...\ndef main(a): ...\ndef evaluate(output, /, limit=-1.5e-3, flag=False, text="a" "b"):\n    def evaluate(inner): ...\n', ["output"], ["output"]],
  ["class A:\n    def evaluate(self, wrong): ...\n\ndef evaluate(self, output): ...", ["output"], ["output"]],
])("Python signature %j", (code, names, required) => {
  const inputs = codeInputs(code, undefined);
  expect(inputs.names).toEqual(names);
  expect([...inputs.required]).toEqual(required);
  expect(inputs.anyName).toBe(false);
});
