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
  /** The version that the attached evaluation is bound to. */
  pin?: string;
  template?: Json;
  versions?: Json[];
  /** More evaluations that are attached already. */
  others?: Json[];
  /** The server refuses to change an evaluation. */
  refuses?: boolean;
}

/** A dataset with the columns `output` and `answer` (or others) and one evaluator, `quality`. */
function server(code: string | null, { columns = ["output", "answer"], language = "python", attached, pin, template, versions = [], others = [], refuses }: Setup = {}) {
  const metrics: Json[] = attached ? [{ id: "metric", name: "quality", template_id: "template", config: attached, pinned_version_id: pin ?? null }] : [];
  metrics.push(...others);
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
    fetch: async (url, init) => refuses && url.includes("/edit_and_run_user_eval/")
      ? new Response(JSON.stringify({ status: false, message: "Unknown function params: nope" }), { status: 400 })
      : new Response(JSON.stringify({ status: true, result: answer(new URL(url).pathname, init.body ? JSON.parse(String(init.body)) : {}) }), {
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

  test("an attached evaluation keeps its other settings when the call replaces its mapping", async () => {
    const attached = {
      mapping: { output: "output-id", expected: "old-id" },
      run_config: { pass_threshold: 0.9, agent_mode: "quick" },
      params: { limit: 7 },
      reason_column: false,
    };
    const mapping = { output: "output", expected: "answer" };
    const sent = { output: "output-id", expected: "answer-id" };
    expect(await server(POSITIONAL, { attached }).run({ mapping })).toEqual({ ...attached, mapping: sent });
    // Settings of the call are added to them, also when the mapping is the same.
    const config = { run_config: { pass_threshold: 0.5 }, params: { strict: true } };
    const changed = { ...attached, run_config: { pass_threshold: 0.5, agent_mode: "quick" }, params: { limit: 7, strict: true } };
    expect(await server(POSITIONAL, { attached }).run({ mapping, config })).toEqual({ ...changed, mapping: sent });
    const same = { ...attached, mapping: sent };
    expect(await server(POSITIONAL, { attached: same }).run({ mapping, config })).toEqual({ ...changed, mapping: sent });
    expect(await server(POSITIONAL, { attached: same }).run({ mapping, config: { run_config: { pass_threshold: 0.9 } } })).toBeUndefined();
    expect(warnings()).toEqual([]);
  });

  test.each([
    ["follows the evaluator when no version is chosen", undefined, null],
    ["stays bound to the version that is chosen", "v1", "v1"],
    ["follows the evaluator when the chosen version is deleted", "v0", null],
  ])("a new mapping: the attached evaluation %s", async (_what, pin, sent) => {
    const versions = [
      { id: "v2", version_number: 2, is_default: true, config_snapshot: { code: POSITIONAL } },
      { id: "v1", version_number: 1, is_default: false, config_snapshot: { code: POSITIONAL } },
    ];
    const run_config = { pass_threshold: 0.9 };
    const mapping = { output: "output", expected: "expected" };
    // With a mapping in the call, and without one for an evaluation that has none.
    for (const [attached, params] of [[{ mapping: { output: "old" }, run_config }, { mapping }], [{ mapping: {}, run_config }, {}]] as const) {
      const { run, changes } = server(POSITIONAL, { columns: ["output", "expected"], attached, pin, versions, template: { version_count: 2 } });
      expect(await run(params)).toEqual({ mapping: { output: "output-id", expected: "expected-id" }, run_config });
      expect(changes[0][0]).toBe("edit_and_run_user_eval");
      expect(changes[0][1]).toHaveProperty("pinned_version_id", sent);
    }
  });

  test("a new mapping leaves out the code that the app stored when the evaluation was attached", async () => {
    const run_config = { pass_threshold: 0.4 };
    const definition = { output: "score", rule_prompt: "the prompt from when it was attached" };
    const stored = { ...definition, code: "def evaluate(output, expected):\n    return 0.5\n" };
    const sentMapping = { output: "output-id", expected: "answer-id" };
    const mapping = { output: "output", expected: "answer" };
    const old = { mapping: { output: "output-id", expected: "old-id" }, run_config, config: stored };
    expect(await server(POSITIONAL, { attached: old }).run({ mapping })).toEqual({ mapping: sentMapping, run_config, config: definition });
    // Also when the call gives no mapping, and with settings of the call.
    const columns = ["output", "expected"];
    const byName = { output: "output-id", expected: "expected-id" };
    expect(await server(POSITIONAL, { columns, attached: { ...old, mapping: {} } }).run()).toEqual({ mapping: byName, run_config, config: definition });
    const config = { run_config: { pass_threshold: 0.6 } };
    expect(await server(POSITIONAL, { attached: old }).run({ mapping, config })).toEqual({ mapping: sentMapping, ...config, config: definition });
    // Code that the call gives is an edit on purpose. Without a change, nothing is written.
    const own = { config: { code: POSITIONAL } };
    expect(await server(POSITIONAL, { attached: old }).run({ mapping, config: own })).toEqual({
      mapping: sentMapping, run_config, config: { ...definition, code: POSITIONAL },
    });
    expect(await server(POSITIONAL, { attached: { ...old, mapping: sentMapping } }).run({ mapping })).toBeUndefined();
  });

  describe("a config for an attached evaluation, without a mapping in the call", () => {
    const mapping = { output: "output-id", expected: "answer-id" };
    const judgePrompt = { rule_prompt: "the prompt from when it was attached" };
    const attached = { mapping, run_config: { pass_threshold: 0.4, agent_mode: "quick" }, config: judgePrompt, params: { limit: 7 } };
    const strict = { run_config: { pass_threshold: 0.9 } };

    test("a threshold alone counts, and all the rest stays", async () => {
      const versions = [
        { id: "v2", version_number: 2, is_default: true, config_snapshot: { code: POSITIONAL } },
        { id: "v1", version_number: 1, is_default: false, config_snapshot: { code: POSITIONAL } },
      ];
      for (const pin of [undefined, "v1"]) {
        const { run, changes } = server(POSITIONAL, { attached, pin, versions, template: { version_count: 2 } });
        expect(await run({ config: strict })).toEqual({ ...attached, run_config: { pass_threshold: 0.9, agent_mode: "quick" } });
        expect(changes[0][0]).toBe("edit_and_run_user_eval");
        expect(changes[0][1]).toHaveProperty("pinned_version_id", pin ?? null);
      }
    });

    test("a threshold outside of run_config is not hidden by an older one in it", async () => {
      const sent = await server(POSITIONAL, { attached }).run({ config: { pass_threshold: 0.9 } });
      expect(sent).toEqual({ ...attached, pass_threshold: 0.9, run_config: { pass_threshold: 0.9, agent_mode: "quick" } });
    });

    test("a threshold and code count together", async () => {
      const config = { ...strict, config: { code: BOTH } };
      const sent = await server(POSITIONAL, { attached }).run({ config });
      expect(sent).toEqual({ ...attached, run_config: { pass_threshold: 0.9, agent_mode: "quick" }, config: { ...judgePrompt, code: BOTH } });
    });

    test("one that is equal to the stored settings changes nothing", async () => {
      for (const config of [{}, { run_config: { pass_threshold: 0.4 } }, { params: { limit: 7 }, config: judgePrompt }, attached]) {
        expect(await server(POSITIONAL, { attached }).run({ config })).toBeUndefined();
      }
    });

    test("two evaluations in one call take it, and each keeps its own settings", async () => {
      const second = { id: "second", name: "other", template_id: "template", pinned_version_id: null, config: { mapping, run_config: { pass_threshold: 0.8, check_internet: true } } };
      const { run, changes } = server(POSITIONAL, { attached, others: [second] });
      await run({ evalTemplates: ["quality", "other"], config: strict });
      expect(changes.map(([step]) => step)).toEqual(["edit_and_run_user_eval", "edit_and_run_user_eval", "start_evals_process"]);
      expect(changes[0][1].config).toEqual({ ...attached, run_config: { pass_threshold: 0.9, agent_mode: "quick" } });
      expect(changes[1][1]).toMatchObject({ name: "other", config: { mapping, run_config: { pass_threshold: 0.9, check_internet: true } } });
      // Only the one that differs is changed.
      await run({ evalTemplates: ["quality", "other"], config: { run_config: { pass_threshold: 0.8 } } });
      expect(changes.map(([step, body]) => [step, body.name])).toEqual([["edit_and_run_user_eval", "quality"], ["start_evals_process", undefined]]);
    });

    test("a value takes the place of the column that is mapped", async () => {
      const code = 'def evaluate(output, word: str = "a"):\n    return output == word\n';
      const config = { params: { word: "b" } };
      const stored = { mapping: { output: "output-id", word: "answer-id" }, params: { word: "a" } };
      expect(await server(code, { attached: stored }).run({ config })).toEqual({ mapping: { output: "output-id" }, ...config });
    });

    test.each([
      [{ run_config: { pass_threshold: 5 } }, "config.run_config.pass_threshold must be between 0 and 1"],
      [{ run_config: { pass_threshold: "high" } }, "config.run_config.pass_threshold must be between 0 and 1"],
      [{ pass_threshold: -1 }, "config.pass_threshold must be between 0 and 1"],
      [{ run_config: 0.9 }, "config.run_config must be an object"],
      ["strict", "config must be an object"],
    ])("a wrong one is refused before anything is changed: %j", async (config, message) => {
      const { run, changes } = server(POSITIONAL, { attached });
      await expect(run({ config })).rejects.toThrow(message);
      expect(changes).toEqual([]);
    });

    test("nothing is scored when the server refuses it", async () => {
      const { run, changes } = server(POSITIONAL, { attached, refuses: true });
      await expect(run({ config: { params: { nope: 1 } } })).rejects.toThrow("Unknown function params: nope");
      expect(changes).toEqual([]);
    });
  });

  describe("code that the call gives", () => {
    const own = "def evaluate(answer):\n    return 0.6\n";
    const config = { config: { code: own } };
    const mapping = { answer: "answer-id" };

    test("runs from the first call: it is sent as an edit right after the evaluation is attached", async () => {
      const { run, changes } = server(POSITIONAL);
      expect(await run({ config })).toEqual({ ...config, mapping });
      expect(changes.map(([step]) => step)).toEqual(["add_user_eval", "edit_and_run_user_eval", "start_evals_process"]);
      expect(changes[1][1]).toMatchObject({ name: "quality", template_id: "template", config: { ...config, mapping }, pinned_version_id: null, run: false });
      // Without own code, attaching is all.
      const plain = server(BOTH, { columns: ["output", "expected"] });
      await plain.run();
      expect(plain.changes.map(([step]) => step)).toEqual(["add_user_eval", "start_evals_process"]);
    });

    test("is sent for an attached evaluation without a mapping in the call, also when it equals the stored copy", async () => {
      const run_config = { pass_threshold: 0.4 };
      for (const stored of [{}, { config: { code: own } }]) {
        const { run, changes } = server(POSITIONAL, { attached: { mapping, run_config, ...stored } });
        expect(await run({ config })).toEqual({ mapping, run_config, ...config });
        expect(changes[0][0]).toBe("edit_and_run_user_eval");
      }
    });

    test("takes only its own inputs from the mapping that is attached", async () => {
      const attached = { mapping: { output: "output-id", expected: "old-id" } };
      expect(await server(POSITIONAL, { attached }).run({ config })).toEqual({ ...config, mapping });
      const any = { config: { code: "def evaluate(**kwargs):\n    return float(len(kwargs) > 1)\n" } };
      expect(await server(POSITIONAL, { attached }).run({ config: any })).toEqual({ ...any, ...attached });
    });
  });

  describe("a parameter with a text, number or boolean default", () => {
    const KEYWORD = 'def evaluate(output, keyword: str = "", limit=3, strict=False):\n    return keyword in output\n';
    const COLUMNS = ["output", "keyword", "limit"];
    const FROM_COLUMNS = { output: "output-id", keyword: "keyword-id" };
    const schema = { keyword: { type: "string", default: "" }, limit: { type: "integer", default: 3 }, strict: { type: "boolean", default: false } };
    const template = { config: { required_keys: [], function_params_schema: schema } };
    const params = { keyword: "", limit: 3, strict: false };

    test("takes the column with its name when the default is a text, with one warning", async () => {
      expect(await server(KEYWORD, { columns: COLUMNS, template }).run()).toEqual({ mapping: FROM_COLUMNS });
      expect(warnings()).toEqual([
        "Eval template 'quality' has parameters with a default and the name of a dataset column. It takes the dataset column for 'keyword'; " +
          "set config.params to use a value instead. It keeps the default for 'limit'; add it to mapping to use the dataset column, as text.",
      ]);
    });

    test("does so in JavaScript, and in an evaluation that is attached without a mapping", async () => {
      const code = "function evaluate({ output, keyword = '', limit = 3 }) { return output.includes(keyword); }";
      expect(await server(code, { language: "javascript", columns: COLUMNS }).run()).toEqual({ mapping: FROM_COLUMNS });
      expect(await server(KEYWORD, { columns: COLUMNS, template, attached: { mapping: {}, params } }).run()).toEqual({ mapping: FROM_COLUMNS, params });
      expect(warnings()).toHaveLength(2);
    });

    test("keeps its default without such a column, and a value that is set", async () => {
      expect(await server(KEYWORD, { template }).run()).toEqual({ mapping: { output: "output-id" } });
      const config = { params: { keyword: "cat", limit: 3 } };
      expect(await server(KEYWORD, { columns: COLUMNS, template }).run({ config })).toEqual({ ...config, mapping: { output: "output-id" } });
      const attached = { mapping: { output: "output-id" }, params: { ...params, keyword: "cat", limit: 9 } };
      expect(await server(KEYWORD, { columns: COLUMNS, template, attached }).run()).toBeUndefined();
      expect(warnings()).toEqual([]);
    });

    test("keeps its default when a mapping leaves it out, with a warning", async () => {
      expect(await server(KEYWORD, { columns: COLUMNS, template }).run({ mapping: { output: "output" } })).toEqual({ mapping: { output: "output-id" } });
      const attached = { mapping: { output: "output-id" }, params };
      expect(await server(KEYWORD, { columns: COLUMNS, template, attached }).run()).toBeUndefined();
      expect(warnings()).toEqual(Array(2).fill(expect.stringContaining("column. It keeps the default for 'keyword', 'limit'; add it to mapping")));
    });

    test("is left alone in a built-in evaluator, whose settings win over a column", async () => {
      expect(await server(KEYWORD, { columns: COLUMNS, template: { ...template, owner: "system" } }).run()).toEqual({ mapping: { output: "output-id" } });
      expect(warnings()).toEqual([]);
    });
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

  test.each([
    ["def evaluate(input=None, output=None, context=None, **kwargs):\n    return bool(context)\n", "python"],
    ["def evaluate(input=None, output=None, **kwargs):\n    return bool(kwargs['row_context'])\n", "python"],
    ["function evaluate({ input, output, context }) { return Boolean(context.row); }", "javascript"],
  ])("an evaluator that reads the row may miss an input with a default, with a warning: %j", async (code, language) => {
    // The server does not tell that such a template was made with data_injection.
    for (const attached of [undefined, { mapping: {} }]) {
      expect(await server(code, { language, attached }).run()).toEqual({ mapping: { output: "output-id" } });
    }
    expect(warnings()).toEqual(Array(2).fill(expect.stringMatching(/runs without a value for 'input'\. .*full_row: true/)));
  });

  test.each([
    "def evaluate(input, output=None, context=None):\n    return bool(context)\n",
    "def evaluate(input=None, output=None, context=None):\n    # context: the row\n    return bool(output)\n",
  ])("reading the row does not hide an input that the code needs: %j", async (code) => {
    await expect(server(code).run()).rejects.toThrow("needs a value for 'input'");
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
    ['def evaluate(output="", limit=3): ...', {}, OUTPUT, null],
    ['def evaluate(text: str = "", limit=3): ...', {}, { text: "output.value" }, "It takes the span field for 'text'"],
    ['def evaluate(output, question="", limit=3): ...', { mapping: OUTPUT }, OUTPUT, "It keeps the default for 'question'"],
    ["def evaluate(output, answer=3): ...", {}, OUTPUT, "It keeps the default for 'answer'"],
    ['def evaluate(output, question=""): ...', { config: { params: { question: "why" } } }, OUTPUT, null],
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
