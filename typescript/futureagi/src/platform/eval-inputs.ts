// The inputs an eval template takes.
//
// A template lists its inputs as required keys, except a code evaluator: its inputs are the parameters of its
// `evaluate` (or `main`) function. The runner fills a parameter that has no value with None, so a missing input gives
// a score and not an error. The rules are those of the Python client (_eval_inputs.py).

import { isRecord } from "./errors";
import type { EvalTemplateDetailResponseResult } from "./models";

/** What is known about the inputs of an evaluator. */
export interface EvalInputs {
  /** All of them, in order. */
  readonly names: readonly string[];
  /** Without a value for one of these the score is certainly wrong. */
  readonly required: ReadonlySet<string>;
  /** The evaluator may or may not work without these. */
  readonly unsure: ReadonlySet<string>;
  /** The template itself lists these as optional. */
  readonly optional: ReadonlySet<string>;
  /**
   * Parameters with a default such as "cat", 100 or True, which are not in `names`: the platform counts them as
   * settings. True when the default is a text. A cell reaches the code as text, so only these can take a column.
   */
  readonly settings: ReadonlyMap<string, boolean>;
  /** The code uses the context, which can hold the whole row, so it may not need an input that has a default. */
  readonly readsRow?: boolean;
  /** The code may read inputs under names that are not listed here. */
  readonly anyName: boolean;
}

const NONE: ReadonlySet<string> = new Set();
const UNREADABLE: EvalInputs = { names: [], required: NONE, unsure: NONE, optional: NONE, settings: new Map(), anyName: true };

const STANDARD_INPUTS = new Set(["input", "output", "expected"]);
// Parameters that the runner fills by itself.
const NOT_INPUTS = new Set([
  "self", "cls", "context", "row_context", "span_context", "trace_context", "session_context", "call_context",
]);
const ROW_FLAGS = [
  "full_row", "fullRow", "dataset_row", "datasetRow", "span_context", "spanContext", "trace_context", "traceContext",
  "session_context", "sessionContext", "call_context", "callContext",
];

const PYTHON_NAME = /^[\p{L}_][\p{L}\p{N}_]*$/u;
// True, 100, -0.5, "text": such a default makes a setting of the evaluator, not a value of the row.
const PYTHON_SETTING = /^(?:True|False|[+-]?\.?\d[\w.]*(?:[eE][+-]?\d+)?|[rRuU]?""(?:\s*[rRuU]?"")*)$/;
const JS_ENTRY = /\bfunction\s+(?:evaluate|main)\s*\(\s*(?:\{([^{}]*)\}\s*)?\)/;
const JS_PARAMETER = /^([A-Za-z_$][\w$]*)\s*(?:=\s*(\S[\s\S]*))?$/;

/** Python code with every string written as "" and without comments. */
function withoutText(code: string): string {
  let out = "";
  for (let i = 0; i < code.length; i++) {
    const char = code[i];
    if (char === "#") {
      const end = code.indexOf("\n", i);
      if (end < 0) break;
      i = end - 1;
    } else if (char === '"' || char === "'") {
      out += '""';
      const end = code.startsWith(char.repeat(3), i) ? char.repeat(3) : char;
      for (i += end.length; i < code.length && !code.startsWith(end, i); i++) {
        if (code[i] === "\\") i++;
      }
      i += end.length - 1;
    } else {
      out += char;
    }
  }
  return out;
}

interface Parameter {
  name: string;
  default?: string;
}

/** The parameters from `start`, which is after the opening bracket, and the index after the closing one. */
function pythonParameters(code: string, start: number): { parameters: Parameter[]; end: number } | undefined {
  const parameters: Parameter[] = [];
  let text = "";
  let equals = -1;
  let depth = 0;
  const add = () => {
    // An annotation follows the name.
    const name = (equals < 0 ? text : text.slice(0, equals)).split(":")[0].trim();
    parameters.push(equals < 0 ? { name } : { name, default: text.slice(equals + 1).trim() });
    text = "";
    equals = -1;
  };
  for (let i = start; i < code.length; i++) {
    const char = code[i];
    if (depth === 0 && char === ")") {
      if (text.trim()) add();
      return { parameters, end: i + 1 };
    }
    // A comma between the parameters of a lambda belongs to the default.
    if (depth === 0 && char === "," && !(equals >= 0 && /^\s*lambda\b[^:]*$/.test(text.slice(equals + 1)))) {
      add();
      continue;
    }
    if (depth === 0 && char === "=" && equals < 0) equals = text.length;
    else if ("([{".includes(char)) depth++;
    else if (")]}".includes(char)) depth--;
    text += char;
  }
  return undefined;
}

/** The top-level function `name`: its parameters and its body. Undefined when it is not there or may be another one. */
function pythonFunction(code: string, name: string): { parameters: Parameter[]; body: string } | undefined {
  const last = [...code.matchAll(new RegExp(`^(?:async[ \\t]+)?def[ \\t]+${name}[ \\t]*\\(`, "gm"))].pop();
  if (!last) return undefined;
  const signature = pythonParameters(code, last.index! + last[0].length);
  if (!signature) return undefined;
  // A decorator or a second binding of the name may change what is called.
  const decorated = /^@.*$/.test(code.slice(0, last.index).trimEnd().split("\n").pop() ?? "");
  if (decorated || new RegExp(`^${name}[ \\t]*(?::[^=\\n]*)?=(?!=)`, "m").test(code)) return undefined;
  const rest = code.slice(signature.end);
  const next = rest.search(/\n(?=[^\s)])/);
  return { parameters: signature.parameters, body: next < 0 ? rest : rest.slice(0, next) };
}

function pythonInputs(source: string): EvalInputs {
  const code = withoutText(source);
  const hasEvaluate = /^(?:async[ \t]+)?def[ \t]+evaluate[ \t]*\(/m.test(code);
  const entry = pythonFunction(code, hasEvaluate ? "evaluate" : "main");
  if (!entry) return UNREADABLE;
  const names: string[] = [];
  const required = new Set<string>();
  const settings = new Map<string, boolean>();
  let anyName = false;
  for (const { name, default: value } of entry.parameters) {
    if (name.startsWith("**")) {
      anyName = new RegExp(`(?<![\\w.])${name.slice(2).trim()}(?!\\w)`).test(entry.body);
    } else if (name !== "/" && !name.startsWith("*")) {
      if (!PYTHON_NAME.test(name)) return UNREADABLE;
      if (NOT_INPUTS.has(name)) continue;
      if (value !== undefined && !STANDARD_INPUTS.has(name) && PYTHON_SETTING.test(value)) {
        settings.set(name, value.includes('"'));
        continue;
      }
      names.push(name);
      if (value === undefined) required.add(name);
    }
  }
  // A name in a text, as in kwargs["row_context"], is not in `code`.
  const readsRow = /(?<![\w.])(?:row_)?context(?!\w)/.test(entry.body) || /["']row_context["']/.test(source);
  return { names, required, unsure: NONE, optional: NONE, settings, readsRow, anyName };
}

/** Reads `function evaluate({ output, expected, ...rest })`. Nothing there marks an input as required. */
function javascriptInputs(code: string): EvalInputs {
  const entry = JS_ENTRY.exec(code);
  if (!entry) return UNREADABLE;
  const names: string[] = [];
  const unsure = new Set<string>();
  const settings = new Map<string, boolean>();
  let anyName = false;
  for (const part of (entry[1] ?? "").split(",").map((text) => text.trim())) {
    if (part.startsWith("...")) {
      anyName = true;
    } else if (part) {
      const parameter = JS_PARAMETER.exec(part);
      if (!parameter) return UNREADABLE;
      const [, name, value] = parameter;
      if (NOT_INPUTS.has(name)) continue;
      if (value !== undefined && value !== "null" && value !== "undefined" && !STANDARD_INPUTS.has(name)) {
        settings.set(name, /^["'`]/.test(value));
        continue;
      }
      names.push(name);
      if (value === undefined) unsure.add(name);
    }
  }
  const body = code.slice(entry.index + entry[0].length).replace(/\/\*[\s\S]*?\*\/|\/\/[^\n]*/g, "");
  const readsRow = /(?<![\w$.])(?:row_)?context(?![\w$])/.test(body);
  return { names, required: NONE, unsure, optional: NONE, settings, readsRow, anyName };
}

/** Reads the inputs of a code evaluator from its code. */
export function codeInputs(code: string, language: unknown): EvalInputs {
  return String(language || "python").toLowerCase() === "javascript" ? javascriptInputs(code) : pythonInputs(code);
}

/** The code of a template's working copy, or undefined when it is not a code evaluator. */
export function templateCode(template: EvalTemplateDetailResponseResult): string | undefined {
  const code = template.code || (isRecord(template.config) ? template.config.code : undefined);
  return typeof code === "string" && code ? code : undefined;
}

/** The inputs a template lists itself, or undefined when it lists none. */
export function declaredInputs(template: EvalTemplateDetailResponseResult): EvalInputs | undefined {
  const config = isRecord(template.config) ? template.config : {};
  const listed = [template.required_keys, config.required_keys, config.requiredKeys].find(
    (keys): keys is unknown[] => Array.isArray(keys) && keys.length > 0,
  );
  if (!listed) return undefined;
  const names = listed.filter((key): key is string => typeof key === "string" && key !== "");
  const mayMiss = config.optional_keys ?? config.optionalKeys;
  const optional = new Set<string>(Array.isArray(mayMiss) ? mayMiss.filter((key) => typeof key === "string") : []);
  const needed = new Set(names.filter((name) => !optional.has(name)));
  // The variables in the prompt of a user's own evaluator count as required keys, but the prompt may handle a missing
  // one ("{% if context %}"), and the server runs it without them.
  const isSystem = template.owner === "system";
  return { names, required: isSystem ? needed : NONE, unsure: isSystem ? NONE : needed, optional, settings: new Map(), anyName: false };
}

/** Whether the run hands the evaluator the row itself (`data_injection`), so it needs no mapping. */
export function getsWholeRow(templateConfig: unknown, bindingConfig: unknown): boolean {
  const binding = isRecord(bindingConfig) ? bindingConfig : {};
  for (const config of [binding.run_config, binding, templateConfig]) {
    const chosen = isRecord(config) ? config.data_injection : undefined;
    if (chosen !== undefined && chosen !== null) {
      return isRecord(chosen) && ROW_FLAGS.some((flag) => Boolean(chosen[flag]));
    }
  }
  return false;
}

/**
 * The settings that run with the default in the code: `mapping` leaves them out, and neither `config.params` of the call
 * nor that of the attached evaluation sets another value. The server stores the defaults in the latter. A built-in
 * evaluator has none here, since its settings win over a mapped value.
 */
export function defaultSettings(
  inputs: EvalInputs, template: EvalTemplateDetailResponseResult, mapping: Record<string, string>,
  config: unknown, attached?: unknown,
): string[] {
  if (template.owner === "system") return [];
  const paramsOf = (value: unknown) => (isRecord(value) && isRecord(value.params) ? value.params : {});
  const schema = isRecord(template.config) && isRecord(template.config.function_params_schema) ? template.config.function_params_schema : {};
  const given = paramsOf(config);
  const stored = paramsOf(attached);
  return [...inputs.settings.keys()].filter((key) => {
    const entry = schema[key];
    const isChanged = Object.hasOwn(stored, key) && stored[key] !== (isRecord(entry) ? entry.default : undefined);
    return !Object.hasOwn(mapping, key) && !Object.hasOwn(given, key) && !isChanged;
  });
}

export const quoted = (names: Iterable<string>): string => [...names].map((name) => `'${name}'`).join(", ");

export const unknownInputs = (name: string): string =>
  `The inputs of eval template '${name}' cannot be read from its code, so it runs without any value. ` +
  "Pass mapping, or mapping: {} if it needs none.";

/** For settings that have the name of a `source`: those that take its value, and those that keep their default. */
export const settingsWithSource = (name: string, taken: string[], kept: string[], source: string): string =>
  `Eval template '${name}' has parameters with a default and the name of a ${source}.` +
  (taken.length ? ` It takes the ${source} for ${quoted(taken)}; set config.params to use a value instead.` : "") +
  (kept.length ? ` It keeps the default for ${quoted(kept)}; add it to mapping to use the ${source}, as text.` : "");

export const rowInputs = (name: string, keys: Iterable<string>): string =>
  `Eval template '${name}' runs without a value for ${quoted(keys)}. Add it to mapping if the score needs it. ` +
  "If its code reads the whole row, pass config: { data_injection: { full_row: true } }, else it may get an empty row.";

export const doubtfulInputs = (name: string, keys: Iterable<string>): string =>
  `Eval template '${name}' runs without a value for ${quoted(keys)}. Add it to mapping if the score needs it.`;
