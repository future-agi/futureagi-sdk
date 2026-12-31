// The inputs an eval template takes.
//
// A template lists its inputs as required keys, except a code evaluator: its inputs are the parameters of its
// `evaluate` (or `main`) function. The runner fills a parameter that has no value with None, so a missing input gives
// a score and not an error. The rules are those of the Python client (_eval_inputs.py).

import { isRecord } from "./errors";
import type { EvalTemplateDetailResponseResult } from "./models";

/** The default of a parameter, such as "cat", 100 or True. */
export interface SettingDefault {
  readonly isText: boolean;
  /** Undefined when it cannot be read from the code. */
  readonly value?: unknown;
}

/** What is known about the inputs of an evaluator. */
export interface EvalInputs {
  /** All of them, in order. */
  readonly names: readonly string[];
  /** Without a value for one of these the score is certainly wrong. */
  readonly required: ReadonlySet<string>;
  /** The evaluator may or may not work without these. */
  readonly unsure: ReadonlySet<string>;
  /** The template itself lists these as optional, or the code does not use them. */
  readonly optional: ReadonlySet<string>;
  /** The code compares these with None, so it expects that they can be missing. They are in `unsure` too. */
  readonly mayBeNone?: ReadonlySet<string>;
  /** These have a default other than None, which only JavaScript code gets: Python code gets None. */
  readonly withDefault?: ReadonlySet<string>;
  /** Other names that the code reads from its `**kwargs` or `...rest`. */
  readonly otherNames?: readonly string[];
  /** `otherNames` has all that the code reads from there. */
  readonly areOthersKnown?: boolean;
  /**
   * Parameters with a default such as "cat", 100 or True, which are not in `names`: the platform counts them as
   * settings. A cell reaches the code as text, so only one with a text as default can take a column.
   */
  readonly settings: ReadonlyMap<string, SettingDefault>;
  /** The only names the function can be called with: it fails on any other. Undefined when it takes every name. */
  readonly accepted?: ReadonlySet<string>;
  /** The code uses the row, which it gets only with `data_injection`, so it may not need an input that has a default. */
  readonly readsRow?: boolean;
  /** The code may read inputs under names that are not listed here. */
  readonly anyName: boolean;
  /** Nothing could be read from the code. */
  readonly isUnreadable?: boolean;
  /** The function uses its own default for a setting that has no value. Python code gets None. */
  readonly isJavaScript?: boolean;
}

const NONE: ReadonlySet<string> = new Set();
const UNREADABLE: EvalInputs = {
  names: [], required: NONE, unsure: NONE, optional: NONE, settings: new Map(), anyName: true, isUnreadable: true,
};

const STANDARD_INPUTS = new Set(["input", "output", "expected"]);
// Parameters that the runner fills by itself.
export const NOT_INPUTS: ReadonlySet<string> = new Set([
  "self", "cls", "context", "row_context", "span_context", "trace_context", "session_context", "call_context",
]);
const ROW_NAMES: readonly string[] = ["context", "row_context"];
const ROW_FLAGS = [
  "full_row", "fullRow", "dataset_row", "datasetRow", "span_context", "spanContext", "trace_context", "traceContext",
  "session_context", "sessionContext", "call_context", "callContext",
];

const PYTHON_NAME = /^[\p{L}_][\p{L}\p{N}_]*$/u;
// True, 100, -0.5, "text": such a default makes a setting of the evaluator, not a value of the row.
const PYTHON_SETTING = /^(?:True|False|[+-]?\.?\d[\w.]*(?:[eE][+-]?\d+)?|[rRuU]?"\d+"(?:\s*[rRuU]?"\d+")*)$/;
const JS_ENTRY = /^function\s+\w+\s*\(\s*(?:\{([^{}]*)\}\s*)?\)/;
const JS_PARAMETER = /^([A-Za-z_$][\w$]*)\s*(?:=\s*(\S[\s\S]*))?$/;
const JS_COMMENT = /\/\*[\s\S]*?\*\/|\/\/[^\n]*/y;
const JS_STRING = /"(?:\\[\s\S]|[^"\\\n])*"|'(?:\\[\s\S]|[^'\\\n])*'/y;
// Up to the end of a template text, or to the next expression in it.
const JS_TEMPLATE = /(?:\\[\s\S]|\$(?!\{)|[^`\\$])*(?:`|\$\{)/y;
const JS_REGEX = /\/(?![*/])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\[\n])+\//y;
const JS_WORD = /[\w$]+|[\s\S]/y;
// A "/" after one of these, or at the start, begins a regular expression. After anything else it divides.
const JS_BEFORE_REGEX: ReadonlySet<string> = new Set([
  ..."([{,;=:?!&|+-*%<>~^", "", "return", "typeof", "case", "in", "of", "delete", "void", "throw", "else", "do",
]);

const ESCAPES: Record<string, string> = { n: "\n", t: "\t", r: "\r", "\\": "\\", "'": "'", '"': '"' };

/** The text that is written between two quotes, or undefined when it has an escape that is not read here. */
function unescaped(source: string): string | undefined {
  const escapes = [...source.matchAll(/\\([\s\S])/g)];
  if (escapes.some(([, char]) => !Object.hasOwn(ESCAPES, char))) return undefined;
  return source.replace(/\\([\s\S])/g, (_, char: string) => ESCAPES[char]);
}

function numberIn(source: string): number | undefined {
  const value = Number(source.replace(/^[+-]/, "").replace(/(?<=\w)_(?=\w)/g, ""));
  if (Number.isNaN(value)) return undefined;
  return source.startsWith("-") ? -value : value;
}

/** Reads a default that `PYTHON_SETTING` matches, with its strings in `texts`. */
function pythonDefault(source: string, texts: readonly string[]): SettingDefault {
  if (!source.includes('"')) {
    return { isText: false, value: source === "True" || source === "False" ? source === "True" : numberIn(source) };
  }
  const parts = [...source.matchAll(/([rRuU]?)"(\d+)"/g)].map(([, prefix, index]) =>
    prefix.toLowerCase() === "r" ? texts[Number(index)] : unescaped(texts[Number(index)]));
  return { isText: true, value: parts.includes(undefined) ? undefined : parts.join("") };
}

function javascriptDefault(source: string): SettingDefault {
  if (source === "true" || source === "false") return { isText: false, value: source === "true" };
  const text = /^(["'`])((?:\\[\s\S]|(?!\1)[^\\])*)\1$/.exec(source);
  if (text) return { isText: true, value: text[1] === "`" && text[2].includes("${") ? undefined : unescaped(text[2]) };
  return { isText: /^["'`]/.test(source), value: numberIn(source) };
}

/** The code between the braces of an f-string, without quotes. */
function interpolated(text: string): string {
  let out = "";
  let depth = 0;
  for (let i = 0; i < text.length; i++) {
    const char = text[i];
    if (depth === 0 && char === "{" && text[i + 1] === "{") i++;
    else if (char === "{") depth++;
    else if (char === "}" && depth > 0) depth--;
    else if (depth > 0 && !/["'\\]/.test(char)) out += char;
    if (char === "{" || char === "}") out += " ";
  }
  return out;
}

/**
 * Python code without comments, and with a number in every string: the index of its content in `texts`. The code in an
 * f-string follows it in brackets.
 */
function withoutText(code: string): { code: string; texts: string[] } {
  let out = "";
  const texts: string[] = [];
  for (let i = 0; i < code.length; i++) {
    const char = code[i];
    if (char === "#") {
      const end = code.indexOf("\n", i);
      if (end < 0) break;
      i = end - 1;
    } else if (char === '"' || char === "'") {
      const isFormatted = /(?<!\w)(?:[fF][rR]?|[rR][fF])$/.test(code.slice(Math.max(0, i - 3), i));
      out += `"${texts.length}"`;
      const end = code.startsWith(char.repeat(3), i) ? char.repeat(3) : char;
      const start = i + end.length;
      for (i = start; i < code.length && !code.startsWith(end, i); i++) {
        if (code[i] === "\\") i++;
      }
      texts.push(code.slice(start, i));
      if (isFormatted) out += `(${interpolated(code.slice(start, i))})`;
      i += end.length - 1;
    } else {
      out += char;
    }
  }
  return { code: out, texts };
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

const topLevelFunctions = (code: string, name: string) =>
  [...code.matchAll(new RegExp(`^(?:async[ \\t]+)?def[ \\t]+${name}[ \\t]*\\(`, "gm"))];

/** Whether a function `name` stands in a block of the module, such as `if` or `try`, and not in a function or a class. */
function hasFunctionInBlock(code: string, name: string): boolean {
  const lines = code.split("\n");
  return lines.some((line, at) => {
    let indent = new RegExp(`^([ \\t]+)(?:async[ \\t]+)?def[ \\t]+${name}[ \\t]*\\(`).exec(line)?.[1].length ?? 0;
    if (!indent) return false;
    for (let i = at - 1; i >= 0 && indent > 0; i--) {
      const outer = lines[i].search(/\S/);
      if (outer < 0 || outer >= indent) continue;
      if (/^\s*(?:async[ \t]+)?(?:def|class)\b/.test(lines[i])) return false;
      indent = outer;
    }
    return true;
  });
}

/** Whether the code binds `name` other than by a function at its top level. */
function bindsOtherwise(code: string, name: string): boolean {
  if (new RegExp(`(?<![.\\w])${name}[ \\t]*:=|\\b(?:as|class)[ \\t]+${name}(?!\\w)`).test(code)) return true;
  if (hasFunctionInBlock(code, name)) return true;
  for (const [, imported] of code.matchAll(/(?:^|[:;])[ \t]*(?:from[ \t]+\S+[ \t]+)?import[ \t]+(\([^)]*\)|[^\n;]*)/gm)) {
    if (imported.replace(/[()]/g, "").split(",").some((item) => /^\s*([^\s.]*)/.exec(item)?.[1] === name && !/\sas\s/.test(item))) return true;
  }
  // Without what is in brackets: `call(evaluate=1)` binds nothing.
  let depth = 0;
  let flat = "";
  for (const char of code) {
    if (")]}".includes(char)) depth--;
    if (depth <= 0) flat += char;
    if ("([{".includes(char)) depth++;
  }
  const isTarget = new RegExp(`(?<![.\\w])${name}(?!\\w)(?![ \\t]*[.(\\[])`);
  return flat.replace(/\\\n/g, " ").split(/[\n;]/).some((line) => {
    if (isTarget.test(/\bfor\b(.*?)\bin\b/.exec(line)?.[1] ?? "")) return true;
    return line.split(/(?<![=!<>:])=(?!=)/).slice(0, -1).some((part) => {
      if (/\blambda\b/.test(part)) return false;
      // `if a: evaluate = score` on one line; else an annotation follows the name.
      const isBlock = /^\s*(?:if|elif|else|try|except|finally|with|for|while|def|class|async)\b/.test(part);
      return isTarget.test(isBlock ? part.slice(part.lastIndexOf(":") + 1) : part.split(":")[0]);
    });
  });
}

/** The top-level function `name`: its parameters and its body. Undefined when it is not there or may be another one. */
function pythonFunction(code: string, name: string): { parameters: Parameter[]; body: string } | undefined {
  const last = topLevelFunctions(code, name).pop();
  if (!last) return undefined;
  const signature = pythonParameters(code, last.index! + last[0].length);
  if (!signature) return undefined;
  // A decorator or another binding of the name may change what is called.
  const decorated = /^@.*$/.test(code.slice(0, last.index).trimEnd().split("\n").pop() ?? "");
  if (decorated || bindsOtherwise(code, name)) return undefined;
  const rest = code.slice(signature.end);
  const next = rest.search(/\n(?=[^\s)])/);
  return { parameters: signature.parameters, body: next < 0 ? rest : rest.slice(0, next) };
}

function pythonInputs(source: string): EvalInputs {
  const { code, texts } = withoutText(source);
  // The runner calls `evaluate`, and `main` only when nothing is bound to that name.
  const called = ["evaluate", "main"].find((name) => topLevelFunctions(code, name).length > 0 || bindsOtherwise(code, name));
  const entry = called ? pythonFunction(code, called) : undefined;
  if (!entry) return UNREADABLE;
  const names: string[] = [];
  const required = new Set<string>();
  const optional = new Set<string>();
  const mayBeNone = new Set<string>();
  const withDefault = new Set<string>();
  const settings = new Map<string, SettingDefault>();
  const accepted = new Set<string>();
  let takesAll = false;
  let isRowUsed = false;
  let others: OtherNames | undefined;
  for (const { name, default: value } of entry.parameters) {
    if (name.startsWith("**")) {
      takesAll = true;
      const word = `(?<![\\w.])${name.slice(2).trim()}(?!\\w)`;
      others = otherNames(entry.body, new RegExp(`${word}(?:\\s*(?:\\.\\s*(?:get|pop)\\s*\\(|\\[)\\s*"(\\d+)")?`, "g"), (index) => texts[Number(index)]);
    } else if (name !== "/" && !name.startsWith("*")) {
      if (!PYTHON_NAME.test(name)) return UNREADABLE;
      accepted.add(name);
      if (ROW_NAMES.includes(name)) isRowUsed ||= new RegExp(`(?<![\\w.])${name}(?!\\w)`).test(entry.body);
      if (NOT_INPUTS.has(name)) continue;
      if (value !== undefined && value !== "None") withDefault.add(name);
      if (value !== undefined && !STANDARD_INPUTS.has(name) && PYTHON_SETTING.test(value)) {
        settings.set(name, pythonDefault(value, texts));
        continue;
      }
      names.push(name);
      // The runner passes None for a missing standard input, and an error for any other one.
      const isStandard = STANDARD_INPUTS.has(name);
      const word = `(?<![\\w.])${name}(?!\\w)`;
      if (isStandard && !new RegExp(`${word}(?!\\s*=(?!=))`).test(entry.body)) optional.add(name);
      else if (isStandard && new RegExp(`${word}\\s*(?:is\\s+not|is|==|!=)\\s*None\\b|\\bNone\\s*(?:is\\s+not|is|==|!=)\\s*${word}(?!\\s*[.(\\[])`).test(entry.body)) mayBeNone.add(name);
      else if (value === undefined) required.add(name);
    }
  }
  const readsRow = isRowUsed || (others?.anyName === true && (texts.includes("row_context") || others.otherNames.includes("context")));
  return {
    names, required, unsure: mayBeNone, mayBeNone, optional, withDefault, settings, accepted: takesAll ? undefined : accepted, readsRow,
    ...(others ?? { anyName: false }),
  };
}

type OtherNames = Required<Pick<EvalInputs, "anyName" | "otherNames" | "areOthersKnown">>;

/** What `body` reads from `**kwargs` or `...rest`. `use` finds each use of it, with the name when it has one. */
function otherNames(body: string, use: RegExp, nameOf: (found: string) => string): OtherNames {
  const uses = [...body.matchAll(use)].map((match) => match.slice(1).find((found) => found !== undefined));
  const names = uses.filter((found): found is string => found !== undefined).map(nameOf);
  return { anyName: uses.length > 0, otherNames: [...new Set(names)], areOthersKnown: names.length === uses.length };
}

/** JavaScript code without comments. `//` in a text or a regular expression is none, as in "https://...". */
function withoutJavascriptComments(code: string): string {
  let out = "";
  let before = ""; // the last word or sign
  const openBraces: number[] = []; // in each expression of a template text that is not closed yet
  const matchAt = (pattern: RegExp, at: number): string | undefined => {
    pattern.lastIndex = at;
    return pattern.exec(code)?.[0];
  };
  for (let at = 0; at < code.length;) {
    const char = code[at];
    const comment = char === "/" ? matchAt(JS_COMMENT, at) : undefined;
    if (comment) {
      out += " ";
      at += comment.length;
      continue;
    }
    let found: string | undefined;
    const isTemplate = char === "`" || (char === "}" && openBraces[openBraces.length - 1] === 0);
    if (isTemplate) {
      if (char === "}") openBraces.pop();
      const text = matchAt(JS_TEMPLATE, at + 1);
      if (text?.endsWith("${")) openBraces.push(0);
      found = text === undefined ? undefined : char + text;
    } else if (char === '"' || char === "'") {
      found = matchAt(JS_STRING, at);
    } else {
      found = (char === "/" && JS_BEFORE_REGEX.has(before) ? matchAt(JS_REGEX, at) : undefined) ?? matchAt(JS_WORD, at);
      if (openBraces.length && (char === "{" || char === "}")) openBraces[openBraces.length - 1] += char === "{" ? 1 : -1;
    }
    if (found === undefined) return code; // Not closed: every name counts as used.
    out += found;
    if (/\S/.test(char)) before = isTemplate && found.endsWith("${") ? "{" : found;
    at += found.length;
  }
  return out;
}

/** Reads `function evaluate({ output, expected, ...rest })`. Nothing there marks an input as required. */
function javascriptInputs(source: string): EvalInputs {
  const code = withoutJavascriptComments(source);
  // The runner calls `evaluate`, else `main`. Of two functions with one name the last counts.
  const called = /\bfunction\s+evaluate\b/.test(code) ? "evaluate" : "main";
  const start = [...code.matchAll(new RegExp(`\\bfunction\\s+${called}\\b`, "g"))].pop()?.index;
  const entry = start === undefined || /(?<![\w$.])evaluate\s*=(?![=>])/.test(code) ? null : JS_ENTRY.exec(code.slice(start));
  if (!entry) return UNREADABLE;
  const body = code.slice(start! + entry[0].length);
  const names: string[] = [];
  const unsure = new Set<string>();
  const optional = new Set<string>();
  const mayBeNone = new Set<string>();
  const withDefault = new Set<string>();
  const settings = new Map<string, SettingDefault>();
  let isRowUsed = false;
  let others: OtherNames | undefined;
  for (const part of (entry[1] ?? "").split(",").map((text) => text.trim())) {
    if (part.startsWith("...")) {
      const word = `(?<![\\w$.])${part.slice(3).trim().replace(/\$/g, "\\$&")}(?![\\w$])`;
      const property = `\\s*\\??\\.\\s*([A-Za-z_$][\\w$]*)(?![\\w$]|\\s*\\()`;
      others = otherNames(body, new RegExp(`${word}(?:${property}|\\s*(?:\\?\\.)?\\s*\\[\\s*["']([^"'\\\\]*)["']\\s*\\])?`, "g"), (name) => name);
    } else if (part) {
      const parameter = JS_PARAMETER.exec(part);
      if (!parameter) return UNREADABLE;
      const [, name, value] = parameter;
      if (ROW_NAMES.includes(name)) isRowUsed ||= new RegExp(`(?<![\\w$.])${name}(?![\\w$])`).test(body);
      if (NOT_INPUTS.has(name)) continue;
      const hasDefault = value !== undefined && value !== "null" && value !== "undefined";
      if (hasDefault && !STANDARD_INPUTS.has(name)) {
        settings.set(name, javascriptDefault(value));
        continue;
      }
      names.push(name);
      if (hasDefault) withDefault.add(name);
      const isStandard = STANDARD_INPUTS.has(name);
      if (isStandard && [...code.matchAll(new RegExp(`\\b${name}\\b`, "g"))].length === 1) {
        optional.add(name);
        continue;
      }
      // A missing input is undefined, which is not === null.
      if (isStandard && new RegExp(`(?<![.\\w$])${name}\\s*(?:[!=]=\\s*null|[!=]==?\\s*undefined)\\b`).test(code)) mayBeNone.add(name);
      if (value === undefined || mayBeNone.has(name)) unsure.add(name);
    }
  }
  const readsRow = isRowUsed || (others !== undefined && (/["'`.]row_context\b/.test(body) || others.otherNames.includes("context")));
  return {
    names, required: NONE, unsure, mayBeNone, optional, withDefault, settings, readsRow, isJavaScript: true,
    // Own code needs a mapping then also when it does not use the rest.
    ...(others ? { ...others, anyName: true } : { anyName: false }),
  };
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

/** The settings of an evaluator with their defaults: the server fills these in, also when other code runs. */
export function evaluatorSettings(template: EvalTemplateDetailResponseResult): ReadonlyMap<string, unknown> {
  const schema = isRecord(template.config) ? template.config.function_params_schema : undefined;
  return new Map(Object.entries(isRecord(schema) ? schema : {}).map(([key, entry]) => [key, isRecord(entry) ? entry.default : undefined]));
}

/** The inputs of your own code that have a value in the `params` of `config`, so they need no column. */
export function inputsWithValue(template: EvalTemplateDetailResponseResult, config: unknown): ReadonlySet<string> {
  if (template.owner === "system" || declaredInputs(template) || !isRecord(config) || !isRecord(config.params)) return NONE;
  return new Set(Object.entries(config.params).filter(([, value]) => value != null).map(([key]) => key));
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
  const defaults = evaluatorSettings(template);
  const given = paramsOf(config);
  const stored = paramsOf(attached);
  return [...inputs.settings.keys()].filter((key) => {
    const isChanged = Object.hasOwn(stored, key) && stored[key] !== defaults.get(key);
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

const TAKES_ROW = "The function must take row_context or **kwargs.";

const rowInputs = (name: string, keys: readonly string[], run: InputValues): string =>
  (keys.length ? `${doubtfulInputs(name, keys, run)} Its code reads the row too, which` : `The code of eval template '${name}' reads the row, which`) +
  ` it gets only with config: { data_injection: { full_row: true } }. ${TAKES_ROW}`;

export const notTaken = (name: string, keys: Iterable<string>): string =>
  `The code of eval template '${name}' does not take ${quoted(keys)}, so it is left out of the mapping. Check the name.`;

export const notListed = (name: string, keys: Iterable<string>): string =>
  `The mapping names ${quoted(keys)}, which the code of eval template '${name}' does not list. Check the name.`;

export const ownCodeTakes = (name: string, keys: Iterable<string>): string =>
  `The code in config for '${name}' takes the columns with the names of its inputs: ${quoted(keys)}. Pass mapping to choose others.`;

export const ownCodeReadsRow = (name: string): string =>
  `The code in config for '${name}' reads the row, which it gets only with config: { run_config: { data_injection: ` +
  `{ full_row: true } } }. ${TAKES_ROW}`;

/** What to do about inputs without a value: the mapping to paste for those that are columns of the dataset. */
function howToMap(keys: readonly string[], run: InputValues): string {
  const found = run.columnMapping?.(keys);
  const hasOthers = keys.length > (found?.added.length ?? 0);
  return (found ? ` The dataset has a column ${quoted(found.added)}: to use it, pass mapping: ${written(found.full)}.` : "") +
    (hasOthers ? ` Add ${found ? "the others" : "it"} to mapping if the score needs it.` : "");
}

const doubtfulInputs = (name: string, keys: readonly string[], run: InputValues): string =>
  `Eval template '${name}' runs without a value for ${quoted(keys)}.${howToMap(keys, run)}`;

export const newInputs = (name: string, keys: Iterable<string>): string =>
  `The mapping of '${name}' had nothing for ${quoted(keys)}, so the columns with these names are used and saved with it. ` +
  "Pass mapping to choose others.";

const settingsAsNone = (name: string, values: Record<string, unknown>, canPass: boolean): string =>
  `The code of eval template '${name}' runs with None for ${quoted(Object.keys(values))}, and not with the default in the code. ` +
  (canPass ? `Pass config: { params: ${written(values)} }.` : "The platform takes no value for it: make a new version of the evaluator.");

export const settingsInPlaceOfNull = (name: string, values: Record<string, unknown>): string =>
  `Eval template '${name}' had null for ${quoted(Object.keys(values))} from an earlier call. It runs with the default in its code, ` +
  `which is saved: ${written(values)}. To run with None, pass null in config.params.`;

const settingsStored =(name: string, stored: Record<string, unknown>, values: Record<string, unknown>): string =>
  `Eval template '${name}' runs with ${written(stored)}, which was stored earlier, and not with the default in the code. ` +
  `To use the default, pass config: { params: ${written(values)} }.`;

const settingsAsText = (name: string, keys: Iterable<string>): string =>
  `The code of eval template '${name}' gets the mapped value of ${quoted(keys)} as text: "false" counts as true, and "5" is no number.`;

const settingsBlank =(name: string, values: Record<string, unknown>): string =>
  `For an empty text in params, the platform uses the default of eval template '${name}': ${written(values)}.`;

/** An object as it is written in code, with "<value>" for one that is not known. */
export function written(object: Record<string, unknown>): string {
  const entries = Object.entries(object).map(([key, value]) =>
    `${/^[A-Za-z_$][\w$]*$/.test(key) ? key : JSON.stringify(key)}: ${JSON.stringify(value === undefined ? "<value>" : value)}`);
  return entries.length ? `{ ${entries.join(", ")} }` : "{}";
}

export const isBlank = (value: unknown): boolean => typeof value === "string" && !value.trim();

/** The values that a run gives the inputs of the code: the final mapping and params. */
export interface InputValues {
  mapping: Record<string, string>;
  /** The inputs that have a value in the params. */
  given: ReadonlySet<string>;
  /** The call gave the mapping, so an input with the default None was left out on purpose. */
  isMappedByCall: boolean;
  isRowGiven: boolean;
  isOwnCode?: boolean;
  /** Which of these names are columns of the dataset, and the mapping of today with them added. */
  columnMapping?: (keys: readonly string[]) => { added: string[]; full: Record<string, string> } | undefined;
}

/** The values that a run gives the settings of the code. */
export interface SettingValues {
  mapping: Record<string, string>;
  params: Record<string, unknown>;
  /** The params that this call names, so also a null in it is meant. */
  asked: Record<string, unknown>;
  /** The call gave the mapping. */
  isMappedByCall: boolean;
  /** The settings of the evaluator with their defaults. */
  defaults: ReadonlyMap<string, unknown>;
  /** The server fills in these defaults, as it does when an evaluation is attached. */
  areDefaultsFilled: boolean;
  /** Whether the server stored this value as a default, and nobody chose it. */
  isStoredDefault: (key: string, value: unknown) => boolean;
}

/**
 * A score is never completed without a word when an input or a setting that the code may read does not get what its
 * author expects. This is the one place that decides it: a warning for each such name.
 */
export const valueWarnings = (name: string, inputs: EvalInputs, run: InputValues & SettingValues): string[] =>
  [...inputWarnings(name, inputs, run), ...settingWarnings(name, inputs, run)];

export function inputWarnings(name: string, inputs: EvalInputs, run: InputValues): string[] {
  const { mapping, given } = run;
  const notes: string[] = [];
  const hasValue = (key: string) => Object.hasOwn(mapping, key) || given.has(key);
  if (!run.isRowGiven) {
    const isMeant = (key: string) => run.isMappedByCall && !inputs.required.has(key) && !inputs.unsure.has(key) &&
      (inputs.isJavaScript || !inputs.withDefault?.has(key));
    const without = inputs.names.filter((key) => !hasValue(key) && !inputs.optional.has(key) && !isMeant(key));
    const lacksRow = inputs.readsRow && !ROW_NAMES.some(hasValue);
    if (lacksRow && !run.isOwnCode) notes.push(rowInputs(name, without, run));
    else if (without.length) notes.push(doubtfulInputs(name, without, run));
    if (lacksRow && run.isOwnCode) notes.push(ownCodeReadsRow(name));

    const isListed = (key: string) => inputs.names.includes(key) || inputs.settings.has(key) || NOT_INPUTS.has(key);
    const others = (inputs.otherNames ?? []).filter((key) => !hasValue(key) && !isListed(key));
    if (others.length) {
      notes.push(`The code of eval template '${name}' may read ${quoted(others)}, which has no value.${howToMap(others, run)}`);
    } else if (inputs.anyName && !inputs.areOthersKnown && !run.isMappedByCall) {
      const all = [...Object.keys(mapping), ...given];
      if (!inputs.names.length) {
        if (!all.length) notes.push(unknownInputs(name));
      } else if (all.every(isListed)) {
        notes.push(`The code of eval template '${name}' may read more than ${quoted(inputs.names)}. Pass mapping with all that it needs.`);
      }
    }
  }
  return notes;
}

export function settingWarnings(name: string, inputs: EvalInputs, run: SettingValues): string[] {
  const { mapping, params, asked, defaults } = run;
  const notes: string[] = [];
  const none: Record<string, unknown> = {};
  const stored: Record<string, unknown> = {};
  const blank: Record<string, unknown> = {};
  const asText = [...inputs.settings].filter(([key, { isText }]) => !isText && Object.hasOwn(mapping, key)).map(([key]) => key);
  if (run.isMappedByCall && asText.length) notes.push(settingsAsText(name, asText));
  for (const [key, { value }] of inputs.settings) {
    if (Object.hasOwn(mapping, key)) continue;
    const runs = Object.hasOwn(params, key) ? params[key] : run.areDefaultsFilled ? defaults.get(key) : undefined;
    if (Object.hasOwn(asked, key)) {
      if (isBlank(asked[key]) && defaults.has(key) && !isBlank(defaults.get(key))) blank[key] = defaults.get(key);
    } else if (runs == null) {
      if (!inputs.isJavaScript) none[key] = value;
    } else if (value !== undefined && runs !== value && run.isStoredDefault(key, runs)) stored[key] = runs;
  }
  const chosen = (keys: Record<string, unknown>) => Object.fromEntries(Object.keys(keys).map((key) => [key, inputs.settings.get(key)?.value]));
  const canPass = (key: string) => !defaults.size || defaults.has(key);
  const [passable, others] = [true, false].map((can) => Object.fromEntries(Object.entries(none).filter(([key]) => canPass(key) === can)));
  if (Object.keys(passable).length) notes.push(settingsAsNone(name, passable, true));
  if (Object.keys(others).length) notes.push(settingsAsNone(name, others, false));
  if (Object.keys(stored).length) notes.push(settingsStored(name, stored, chosen(stored)));
  if (Object.keys(blank).length) notes.push(settingsBlank(name, blank));
  return notes;
}
