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
const SETTINGS = "def evaluate(output, expected, limit=3, strict=False):\n    return output == expected\n";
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
  /** The states of a run, in the list of evaluations and in the table, at each look. */
  states?: { list: string[]; table: string[] };
}

/** A dataset with the columns `output` and `answer` (or others) and one evaluator, `quality`. */
function server(code: string | null, { columns = ["output", "answer"], language = "python", attached, pin, template, versions = [], others = [], refuses, states }: Setup = {}) {
  const metrics: Json[] = attached ? [{ id: "metric", name: "quality", template_id: "template", config: attached, pinned_version_id: pin ?? null, column_id: "score" }] : [];
  metrics.push(...others);
  const changes: Array<[string, Json]> = [];
  const looks = { list: 0, table: 0 };
  const isStarted = () => changes.some(([step]) => step === "start_evals_process");
  const detail = { id: "template", required_keys: [], config: { required_keys: [] }, code, code_language: language, version_count: 1, ...template };
  const answer = (path: string, body: Json, isScored: boolean): unknown => {
    if (states && isStarted()) {
      if (path.endsWith("/get_evals_list/")) return { evals: [{ ...metrics[0], status: states.list[looks.list++] }] };
      if (isScored) {
        return { metadata: { is_exact: true, total_rows: 1, has_more: false }, table: [{ row_id: "row", score: { status: "pass", cell_value: "0.6" } }] };
      }
      if (path.endsWith("/get-dataset-table/")) return { column_config: [{ id: "score", name: "quality", status: states.table[looks.table++] }] };
    }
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
      : new Response(JSON.stringify({ status: true, result: answer(new URL(url).pathname, init.body ? JSON.parse(String(init.body)) : {}, url.includes("exact_snapshot")) }), {
        headers: { "content-type": "application/json" },
      }),
  });
  /** Starts the evaluator and returns the config that reached the server, or undefined when none was sent. */
  const run = async (params: Json = {}, wantsResult = false): Promise<unknown> => {
    changes.length = 0;
    const result = await client.evals.run({ dataset: DATASET, evalTemplates: "quality", wait: false, ...params });
    expect(changes[changes.length - 1][0]).toBe("start_evals_process");
    return wantsResult ? result : changes.find(([step]) => step !== "start_evals_process")?.[1].config;
  };
  return { run, changes, looks };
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
    expect(await server(SETTINGS, { attached }).run({ mapping })).toEqual({ ...attached, mapping: sent });
    // Settings of the call are added to them, also when the mapping is the same.
    const config = { run_config: { pass_threshold: 0.5 }, params: { strict: true } };
    const changed = { ...attached, run_config: { pass_threshold: 0.5, agent_mode: "quick" }, params: { limit: 7, strict: true } };
    expect(await server(SETTINGS, { attached }).run({ mapping, config })).toEqual({ ...changed, mapping: sent });
    const same = { ...attached, mapping: sent };
    expect(await server(SETTINGS, { attached: same }).run({ mapping, config })).toEqual({ ...changed, mapping: sent });
    expect(await server(SETTINGS, { attached: same }).run({ mapping, config: { run_config: { pass_threshold: 0.9 } } })).toBeUndefined();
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
        { id: "v2", version_number: 2, is_default: true, config_snapshot: { code: SETTINGS } },
        { id: "v1", version_number: 1, is_default: false, config_snapshot: { code: SETTINGS } },
      ];
      for (const pin of [undefined, "v1"]) {
        const { run, changes } = server(SETTINGS, { attached, pin, versions, template: { version_count: 2 } });
        expect(await run({ config: strict })).toEqual({ ...attached, run_config: { pass_threshold: 0.9, agent_mode: "quick" } });
        expect(changes[0][0]).toBe("edit_and_run_user_eval");
        expect(changes[0][1]).toHaveProperty("pinned_version_id", pin ?? null);
      }
    });

    test("a threshold outside of run_config is not hidden by an older one in it", async () => {
      const sent = await server(SETTINGS, { attached }).run({ config: { pass_threshold: 0.9 } });
      expect(sent).toEqual({ ...attached, pass_threshold: 0.9, run_config: { pass_threshold: 0.9, agent_mode: "quick" } });
    });

    test("a threshold and code count together", async () => {
      const config = { ...strict, config: { code: BOTH } };
      const sent = await server(POSITIONAL, { attached }).run({ config });
      expect(sent).toEqual({ ...attached, run_config: { pass_threshold: 0.9, agent_mode: "quick" }, config: { ...judgePrompt, code: BOTH } });
    });

    test("one that is equal to the stored settings changes nothing", async () => {
      for (const config of [{}, { run_config: { pass_threshold: 0.4 } }, { params: { limit: 7 }, config: judgePrompt }, attached]) {
        expect(await server(SETTINGS, { attached }).run({ config })).toBeUndefined();
      }
    });

    test("two evaluations in one call take it, and each keeps its own settings", async () => {
      const second = { id: "second", name: "other", template_id: "template", pinned_version_id: null, config: { mapping, run_config: { pass_threshold: 0.8, check_internet: true } } };
      const { run, changes } = server(SETTINGS, { attached, others: [second] });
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
      ["python", POSITIONAL],
      ["javascript", "function evaluate({ output, expected }) { return output === expected; }"],
    ])("a value for an input that has no default takes the place of a column, and stays: %s", async (language, code) => {
      const config = { params: { expected: "1" } };
      const sent = { ...config, mapping: { output: "output-id" } };
      // Attached with the column of its name or another one, attached without a mapping, and not attached.
      for (const old of [{ mapping: { output: "output-id", expected: "expected-id" } }, { mapping }, { mapping: {} }, undefined]) {
        for (const columns of [["output", "expected", "answer"], ["output", "answer"]]) {
          expect(await server(code, { language, columns, attached: old }).run({ config })).toEqual(sent);
          expect(await server(code, { language, columns, attached: sent }).run()).toBeUndefined();
        }
      }
      expect(warnings()).toEqual([]);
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
      expect(warnings()).toEqual([expect.stringContaining("'quality' takes the columns with the names of its inputs: 'answer'.")]);
    });

    const COLUMNS = ["output", "expected", "gold"];
    const ATTACHED = { mapping: { output: "output-id", expected: "expected-id" } };
    const evaluator = (settings: Json) => ({
      config: { function_params_schema: Object.fromEntries(Object.entries(settings).map(([key, value]) => [key, { default: value }])) },
    });
    const js = (parameters: string) => `function evaluate({ ${parameters} }) { return 0.6; }`;
    const py = (parameters: string) => `def evaluate(${parameters}):\n    return 0.6\n`;

    test.each([
      ["javascript", js("output, gold")],
      ["javascript", js("output, gold = null")],
      ["python", py("output, gold")],
      ["python", py("output, gold=None")],
      ["python", py("output, gold: Optional[str] = None")],
      ["python", py('output, gold: str = ""')],
    ])("takes the column with the name of a new input, with a warning: %s %s", async (language, code) => {
      const params = { config: { config: { code } } };
      for (const attached of [undefined, ATTACHED]) {
        const { run } = server(POSITIONAL, { language, columns: COLUMNS, attached });
        expect(await run(params)).toEqual({ ...params.config, mapping: { output: "output-id", gold: "gold-id" } });
      }
      expect(warnings()).toEqual([expect.stringContaining("names of its inputs: 'output', 'gold'."), expect.stringContaining("names of its inputs: 'gold'.")]);
      // Without such a column, the call says what to write, and that runs.
      for (const attached of [undefined, ATTACHED]) {
        const { run, changes } = server(POSITIONAL, { language, attached });
        const error: any = await run(params).catch((e) => e);
        expect(error).toBeInstanceOf(EvalRunError);
        expect(error.message).toContain(code.includes('""')
          ? 'needs a value for \'gold\', because the platform does not use the default in this code. Nothing was changed. Pass config: { config: { code }, params: { gold: "" } }.'
          : 'needs a column or a value for \'gold\'. Nothing was changed. Pass mapping: { output: "output", gold: "<column>" }. Columns: \'output\', \'answer\'.');
        expect(changes).toEqual([]);
        expect(await run({ ...params, mapping: { output: "output", gold: "answer" } })).toMatchObject({ mapping: { output: "output-id", gold: "answer-id" } });
        expect(await run({ config: { ...params.config, params: { gold: "Paris" } } })).toMatchObject({ mapping: { output: "output-id" }, params: { gold: "Paris" } });
      }
    });

    test("an input that has no default does not run on null", async () => {
      const call = (parameters: string) => server(POSITIONAL).run({ config: { config: { code: py(parameters) }, params: { gold: null } } });
      await expect(call("output, gold")).rejects.toThrow("needs a column or a value for 'gold'");
      expect(await call("output, gold=None")).toMatchObject({ mapping: { output: "output-id" }, params: { gold: null } });
    });

    test.each([
      // [the settings of the evaluator, the parameters of the code, what the call says, params that make it run]
      [{}, "output, strict: bool = True", "needs a value for 'strict', because", { strict: true }],
      [{}, "output, factor: float = 1_0.5, word = 'it\\'s'", "needs a value for 'factor', 'word', because", { factor: 10.5, word: "it's" }],
      [{ limit: 5 }, "output, limit=10", "needs a value for 'limit', because", { limit: 10 }],
    ])("a setting is not guessed: evaluator %j, code (%s)", async (settings, parameters, message, params) => {
      const code = py(parameters);
      for (const attached of [undefined, { ...ATTACHED, params: settings }]) {
        const { run, changes } = server(POSITIONAL, { attached, template: evaluator(settings) });
        const error: any = await run({ config: { config: { code } } }).catch((e) => e);
        expect(error).toBeInstanceOf(EvalRunError);
        expect(error.message).toContain(`The code in config for 'quality' ${message}`);
        const entries = Object.entries(params).map(([key, value]) => `${key}: ${JSON.stringify(value)}`);
        expect(error.message).toContain(`Nothing was changed. Pass config: { config: { code }, params: { ${entries.join(", ")} } }.`);
        expect(changes).toEqual([]);
        const sent = { config: { code }, params, mapping: { output: "output-id" } };
        expect(await run({ config: { config: { code }, params } })).toEqual(sent);
        // The evaluation has these values from now on.
        expect(await server(POSITIONAL, { attached: sent, template: evaluator(settings) }).run({ config: { config: { code } } })).toEqual(sent);
      }
    });

    test("a setting of the evaluator that the code does not take is sent as null, so that the platform leaves it out", async () => {
      const template = evaluator({ limit: 5, word: "a" });
      const config = { config: { code: py("output, word='a'") } };
      const sent = { ...config, mapping: { output: "output-id" }, params: { limit: null } };
      expect(await server(POSITIONAL, { template }).run({ config })).toEqual(sent);
      const attached = { ...ATTACHED, params: { limit: 5, word: "a" } };
      expect(await server(POSITIONAL, { template, attached }).run({ config })).toEqual({ ...sent, params: { limit: null, word: "a" } });
      // Later calls keep it, also without the code. A value for it in the call is a mistake.
      const versions = [{ id: "v2", version_number: 2, config_snapshot: { code: py("output, word='a'") } }];
      const later = server(POSITIONAL, { template, attached: sent, pin: "v2", versions });
      expect(await later.run()).toBeUndefined();
      expect(await later.run({ config: { run_config: { pass_threshold: 0.9 } } })).toMatchObject({ params: { limit: null } });
      // Other code that takes it runs with the setting of the evaluator again.
      const takes = { config: { code: py("output, limit=5, word='a'") } };
      expect(await server(POSITIONAL, { template, attached: sent }).run({ config: takes })).toEqual({ ...takes, params: {}, mapping: { output: "output-id" } });
      const { run, changes } = server(POSITIONAL, { template });
      await expect(run({ config: { ...config, params: { limit: 7 } } })).rejects.toThrow("does not take 'limit': leave it out of params. Nothing was changed.");
      expect(changes).toEqual([]);
    });

    test("a value in params counts next to a mapping that leaves the input out", async () => {
      const params = { gold: "Paris" };
      const mapping = { output: "output" };
      const config = { config: { code: py("output, gold") }, params };
      expect(await server(POSITIONAL).run({ config, mapping })).toEqual({ ...config, mapping: { output: "output-id" } });
      expect(await server(py("output, gold")).run({ config: { params }, mapping })).toEqual({ params, mapping: { output: "output-id" } });
      expect(warnings()).toEqual([]);
    });

    test("a setting that is the same in both, or that the evaluation has changed, runs", async () => {
      const config = { config: { code: py("output, limit=5, word='a'") } };
      const template = evaluator({ limit: 5, word: "a" });
      expect(await server(POSITIONAL, { template }).run({ config })).toEqual({ ...config, mapping: { output: "output-id" } });
      const params = { limit: 7, word: "a" };
      expect(await server(POSITIONAL, { template, attached: { ...ATTACHED, params } }).run({ config })).toEqual({ ...config, params, mapping: { output: "output-id" } });
    });

    test("JavaScript has its own defaults, except for a setting that the evaluator has too", async () => {
      const template = evaluator({ limit: 5 });
      const call = (parameters: string) => server(js("output"), { language: "javascript", template }).run({ config: { config: { code: js(parameters) } } });
      expect(await call("output, strict = true, tags = []")).toMatchObject({ mapping: { output: "output-id" } });
      await expect(call("output, limit = 10")).rejects.toThrow("needs a value for 'limit', because");
    });

    test("names that the platform would refuse in params are refused before", async () => {
      const code = py("output, limit=5, strict=True");
      const { run, changes } = server(POSITIONAL, { template: evaluator({ limit: 5 }) });
      for (const params of [undefined, { strict: true }]) {
        await expect(run({ config: { config: { code }, params } })).rejects.toThrow(
          "Nothing was changed. The platform takes only the settings of the evaluator ('limit') in params, not 'strict': " +
            "write the value in the code itself, map it to a column, or make a new version of the evaluator with this code.");
      }
      expect(changes).toEqual([]);
      expect(await run({ config: { config: { code } }, mapping: { output: "output", strict: "answer" } })).toMatchObject({ mapping: { output: "output-id", strict: "answer-id" } });
    });

    test("an empty text is not sent in place of a default that the platform would fill in", async () => {
      const code = py("output, word=''");
      const { run, changes } = server(POSITIONAL, { template: evaluator({ word: "a" }) });
      for (const params of [undefined, { word: "" }]) {
        const error: any = await run({ config: { config: { code }, params } }).catch((e) => e);
        expect(error.message).toContain("for an empty text in params, so write the value of 'word' in the code itself.");
        expect(error.message).not.toContain("Pass config");
      }
      expect(changes).toEqual([]);
      const same = server(POSITIONAL, { template: evaluator({ word: "" }) });
      expect(await same.run({ config: { config: { code } } })).toEqual({ config: { code }, mapping: { output: "output-id" } });
    });

    test.each([
      ["def evaluate(**kwargs):\n    return float(len(kwargs) > 1)\n", "python"],
      ["def evaluate(output=None, **kwargs):\n    return kwargs['gold']\n", "python"],
      ["def evaluate(output:\n", "python"],
      ["function evaluate({ output, ...rest }) { return rest.gold; }", "javascript"],
      ["const evaluate = ({ output }) => 1;", "javascript"],
    ])("needs a mapping when it does not tell its inputs: %j", async (code, language) => {
      const config = { config: { code } };
      const { run, changes } = server(POSITIONAL, { language, attached: ATTACHED });
      await expect(run({ config })).rejects.toThrow("does not tell all its inputs. Nothing was changed. Pass mapping with each input, or mapping: {}");
      expect(changes).toEqual([]);
      expect(await run({ config, mapping: { output: "output", gold: "answer" } })).toEqual({ ...config, mapping: { output: "output-id", gold: "answer-id" } });
    });

    test("a mapping of the call is completed too, but not against the one that is attached", async () => {
      const config = { config: { code: "def evaluate(output, expected=None):\n    return output == expected\n" } };
      const call = { config, mapping: { output: "output" } };
      const run = (expected: string) => server(POSITIONAL, { columns: COLUMNS, attached: { mapping: { output: "output-id", expected } } }).run(call);
      expect(await run("expected-id")).toEqual({ ...config, ...ATTACHED });
      await expect(run("gold-id")).rejects.toThrow('Pass mapping: { output: "output", expected: "gold" }.');
    });

    test.each([
      [{ owner: "system" }], [{ template_type: "composite" }], [{ eval_type: "llm" }],
    ])("is refused for an evaluator that would not run it: %j", async (template) => {
      const { run, changes } = server(POSITIONAL, { template });
      await expect(run({ config })).rejects.toThrow("'quality' does not run code from config: only a code evaluator of your own does");
      expect(changes).toEqual([]);
    });

    test("in another language than the evaluator is read in its own", async () => {
      const config = { config: { code: js("answer"), language: "javascript" } };
      expect(await server(POSITIONAL).run({ config })).toEqual({ ...config, mapping });
    });

    test("must be a string", async () => {
      await expect(server(POSITIONAL).run({ config: { config: { code: ["def"] } } })).rejects.toThrow("config.config.code must be the code as a string");
    });
  });

  describe("an evaluator that has changed since it was attached", () => {
    const attached = { mapping: { output: "output-id", expected: "answer-id" }, params: { limit: 5, factor: 1 }, run_config: { pass_threshold: 0.4 } };
    const code = "def evaluate(output, factor=1):\n    return 0.5 * factor\n";
    const template = { config: { function_params_schema: { factor: { default: 1 } } } };
    const sent = { ...attached, mapping: { output: "output-id" }, params: { factor: 1 } };

    test("gets only what its code takes now", async () => {
      expect(await server(code, { attached, template }).run()).toEqual(sent);
      expect(await server(code, { attached, template }).run({ mapping: { output: "answer" } })).toEqual({ ...sent, mapping: { output: "answer-id" } });
      const run_config = { pass_threshold: 0.9 };
      expect(await server(code, { attached, template }).run({ config: { run_config } })).toEqual({ ...sent, run_config });
      expect(await server(code, { attached: sent, template }).run()).toBeUndefined();
      expect(warnings()).toEqual([]);
    });

    test("a new input of JavaScript code that has no value gives a warning", async () => {
      const mapping = { output: "output-id", expected: "expected-id" };
      const run = (parameters: string) =>
        server(`function evaluate({ ${parameters} }) { return 1; }`, { language: "javascript", attached: { mapping } }).run();
      expect(await run("output, expected")).toBeUndefined();
      expect(await run("output, expected, gold")).toBeUndefined();
      expect(warnings()).toEqual([]);
      expect(await run("output, gold")).toBeUndefined();
      expect(warnings()).toEqual([expect.stringContaining("runs without a value for 'gold'. Add it to mapping")]);
    });

    test("keeps all of it when the code takes every name", async () => {
      expect(await server("def evaluate(output, **kwargs):\n    return bool(kwargs)\n", { attached }).run()).toBeUndefined();
    });

    test("an evaluation of an older version does not get the settings that are new", async () => {
      const versions = [
        { id: "v2", version_number: 2, is_default: true, config_snapshot: { code } },
        { id: "v1", version_number: 1, is_default: false, config_snapshot: { code: "def evaluate(output):\n    return 0.5\n" } },
      ];
      const old = { mapping: { output: "output-id" }, run_config: { pass_threshold: 0.4 } };
      const { run } = server(code, { attached: old, pin: "v1", versions, template: { ...template, version_count: 2 } });
      expect(await run()).toBeUndefined();
      expect(await run({ config: { run_config: { pass_threshold: 0.9 } } })).toEqual({ ...old, run_config: { pass_threshold: 0.9 }, params: { factor: null } });
    });
  });

  test("a name in the mapping that the code does not take or list gives a warning", async () => {
    const mapping = { output: "output", expectd: "answer" };
    expect(await server("def evaluate(output, expected=None):\n    return 1\n").run({ mapping })).toEqual({ mapping: { output: "output-id" } });
    expect(await server(BOTH).run({ mapping })).toEqual({ mapping: { output: "output-id", expectd: "answer-id" } });
    expect(warnings()).toEqual([
      expect.stringContaining("'quality' does not take 'expectd', so it is left out of the mapping."),
      expect.stringContaining("The mapping names 'expectd', which the code of eval template 'quality' does not list."),
    ]);
    // Code that reads **kwargs may take it, when all that it lists has a column.
    await server("def evaluate(output=None, **kwargs):\n    return kwargs['expectd']\n").run({ mapping });
    expect(warnings()).toHaveLength(2);
  });

  test.each([
    // [what the list of evaluations says at each look, what the table says, the result]
    ["a run after a failed one ends well", ["Failed", "Failed", "Completed"], ["NotStarted", "Running"], "completed"],
    ["a run after a failed one fails too", ["Failed", "Failed"], ["Running", "Failed"], "failed"],
    ["the list is a moment behind", ["Failed", "Completed"], ["Completed"], "completed"],
    ["the first run fails", ["Running", "Failed"], ["Failed"], "failed"],
    ["a server without the state in the table", ["Failed"], [], "failed"],
  ])("%s", async (_what, list, table, status) => {
    const { run, looks } = server(POSITIONAL, { attached: { mapping: { output: "output-id", expected: "answer-id" } }, states: { list, table } });
    const result = await run({ wait: true, pollIntervalMs: 1, timeoutMs: 1000 }, true);
    expect(result).toMatchObject({ status, rows: status === "completed" ? [{ scores: { quality: 0.6 } }] : [] });
    expect(looks).toEqual({ list: list.length, table: table.length || 1 });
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
    "def evaluate(input, output=None, context=None):\n    return bool(context) and bool(input)\n",
    "def evaluate(input=None, output=None, context=None):\n    # context: the row\n    return output != input\n",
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
    const { run } = server("function evaluate({ output, expected, note = null }) { return output === expected; }", { language: "javascript" });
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
  ['def evaluate(output: Annotated[str, Field(default=None)], b: "x, y" = None, *, c): return output', ["output", "b", "c"], ["output", "c"]],
  ["async def evaluate(\n    output,  # the answer, or (nothing\n    expected,\n    key=lambda a, b: a,\n    mode='a, b)',\n): return output == expected", ["output", "expected", "key"], ["output", "expected"]],
  ['"""\ndef evaluate(wrong): ...\n"""\ndef helper(x): ...\ndef main(a): ...\ndef evaluate(output, /, limit=-1.5e-3, flag=False, text="a" "b"):\n    def evaluate(inner): ...\n    return output\n', ["output"], ["output"]],
  ["class A:\n    def evaluate(self, wrong): ...\n\ndef evaluate(self, output): return output", ["output"], ["output"]],
])("Python signature %j", (code, names, required) => {
  const inputs = codeInputs(code, undefined);
  expect(inputs.names).toEqual(names);
  expect([...inputs.required]).toEqual(required);
  expect(inputs.anyName).toBe(false);
});

describe("which function runs", () => {
  const MAIN = "def main(output):\n    return 0.1\n";
  const EVALUATE = "def evaluate(output):\n    return bool(output)\n";
  test.each([
    `${MAIN}evaluate = score\n`,
    `${MAIN}evaluate: Callable = score\n`,
    `${MAIN}other = evaluate = score\n`,
    `${MAIN}other, evaluate = score, score\n`,
    `${MAIN}if FAST: evaluate = score\n`,
    `${MAIN}from scores import better as evaluate\n`,
    `${MAIN}from scores import (\n    better,\n    evaluate,\n)\n`,
    `${MAIN}class evaluate:\n    pass\n`,
    `${MAIN}for evaluate in scorers:\n    pass\n`,
    `${MAIN}try:\n    import fast\n    def evaluate(output, expected):\n        return 1\nexcept ImportError:\n    pass\n`,
    `${EVALUATE}evaluate = wrap(evaluate)\n`,
    `${EVALUATE}if (evaluate := score):\n    pass\n`,
    `${EVALUATE}from scores import evaluate\n`,
    `${EVALUATE}if FAST:\n    def evaluate(other):\n        return 1\n`,
  ])("cannot be told when the name is bound again: %j", async (code) => {
    expect(codeInputs(code, undefined).isUnreadable).toBe(true);
    await expect(server(POSITIONAL).run({ config: { config: { code } } })).rejects.toThrow("does not tell all its inputs");
  });

  test.each([
    `import evaluate.metrics as metrics\nfrom scores import evaluate as score\n${MAIN}`,
    `${EVALUATE}result = evaluate\nself.evaluate = 1\nrun(evaluate=score, x=[1])\nif evaluate == 1: other = 2\nscores[evaluate] = 1\n`,
    `class A:\n    def evaluate(self, wrong):\n        return 1\n${EVALUATE}`,
    `def outer():\n    if True:\n        def evaluate(wrong):\n            return 1\n${EVALUATE}`,
    `"""\nevaluate = score\n"""\n${EVALUATE}# evaluate = score\n`,
  ])("is told when the name is only used: %j", (code) => {
    expect(codeInputs(code, undefined)).toMatchObject({ names: ["output"] });
  });
});

describe("a standard input that the code can do without", () => {
  // The evaluator for JSON of the app, shortened.
  const APP_JSON = `import json
from typing import Any

def evaluate(input: Any, output: Any, expected: Any, context: dict, **kwargs):
    """Check if the output is valid JSON and matches expected structure."""
    parsed = json.loads(str(output)) if isinstance(output, str) else output
    if expected is None:
        return {"score": 1.0, "reason": "Output is valid JSON"}
    return {"score": float(parsed == json.loads(str(expected))), "reason": f"{len(parsed)} keys"}
`;
  const js = (body: string) => `function evaluate({ input, output, expected }) { return ${body}; }`;

  test.each([
    ["python", APP_JSON],
    ["javascript", js("expected === undefined ? 1 : Number(output === expected)")],
  ])("one that is never used, and one that is compared with None: %s", async (language, code) => {
    const mapping = { output: "output-id" };
    expect(await server(code, { language }).run()).toEqual({ mapping });
    expect(await server(code, { language, attached: { mapping: {} } }).run()).toEqual({ mapping });
    expect(await server(code, { language }).run({ mapping: { output: "output" } })).toEqual({ mapping });
    expect(warnings()).toEqual(Array(3).fill(expect.stringContaining("runs without a value for 'expected'. Add")));
    expect(await server(code, { language, attached: { mapping } }).run()).toBeUndefined();
    expect(warnings()).toHaveLength(3);
    // The columns are taken when they are there.
    const columns = ["input", "output", "expected"];
    expect(await server(code, { language, columns }).run()).toEqual({ mapping: { input: "input-id", output: "output-id", expected: "expected-id" } });
    // As code of the call, the one that is compared needs a word: null is enough.
    const config = { config: { code } };
    await expect(server(POSITIONAL, { language }).run({ config })).rejects.toThrow("needs a column or a value for 'expected'.");
    expect(await server(POSITIONAL, { language }).run({ config: { ...config, params: { expected: null } } })).toEqual({ ...config, params: { expected: null }, mapping });
  });

  test.each([
    ["python", "def evaluate(input, output):\n    return len(f'{input} {output}')\n", ["input", "output"], []],
    ["python", "def evaluate(input, output):\n    note = 'input'  # input\n    return score(output, input=1)\n", ["output"], ["input"]],
    ["python", "def evaluate(input, output):\n    input = str(input)\n    return output\n", ["input", "output"], []],
    ["python", "def evaluate(input, output):\n    return data.input == output and f'{{input}}'\n", ["output"], ["input"]],
    ["python", "def evaluate(output, reference):\n    return output\n", ["output", "reference"], []],
    ["javascript", "function evaluate({ input, output }) { return check('https://example.com', input, output); }", [], []],
    ["javascript", "function evaluate({ input, output }) { /* input */ return output; } // input", [], ["input"]],
  ])("is read from the code: %s %j", (language, code, required, optional) => {
    const inputs = codeInputs(code, language);
    expect([...inputs.required]).toEqual(required);
    expect([...inputs.optional]).toEqual(optional);
  });
});
