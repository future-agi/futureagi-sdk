// Local checks, response checks, results and errors for skill writes. No I/O: `SkillsClient` makes the calls.

import { FutureAGIError, ResponseValidationError, isRecord } from "../platform/errors";

const NAME = /^[a-z0-9]+(-[a-z0-9]+)*$/;
const NAME_MAX = 64;
const LABEL = /^[a-z0-9][a-z0-9-]{0,39}$/;
const TAG = /^[a-z0-9][a-z0-9._-]{0,39}$/;
const DIGEST = /^sha256:[0-9a-f]{64}$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const MAX_LABELS = 20;
const MAX_TAGS = 20;
export const PUSH_NOTE_MAX = 2000;
export const LABEL_NOTE_MAX = 500;

// Matches the server's default protected labels for a new skill (default_protected_labels); change both together.
export const DEFAULT_PROTECTED_ON_NEW_SKILL: ReadonlySet<string> = new Set(["production"]);

// U+203A between "Skills" and "Reviews", built from its code point so no source line holds it raw.
const RELEASE_POINTER = `Protected labels move through a release request: open Skills ${String.fromCharCode(0x203a)} Reviews in the app.`;

export interface SkillFile {
  path: string;
  content: string;
}

/** A pushed version. `unchanged` is true when the bytes matched an existing version and nothing was created. */
export interface SkillVersion {
  readonly skillId: string;
  readonly name: string;
  readonly number: number;
  readonly digest: string;
  readonly unchanged: boolean;
  readonly releaseRevision: number;
}

/** Labels moved to `version` (`applied`) and labels that already pointed at it (`unchanged`). */
export interface SkillLabels {
  readonly skillId: string;
  readonly version: number;
  readonly applied: readonly string[];
  readonly unchanged: readonly string[];
  readonly releaseRevision: number;
}

export interface SkillPublication {
  readonly version: SkillVersion;
  readonly labels: SkillLabels;
}

function quoted(labels: readonly string[]): string {
  return labels.map((label) => `'${label}'`).join(", ");
}

/**
 * A requested label is protected. Protected labels move only through a reviewed release request.
 * `skillId` and `releaseRevision` are null when the skill does not exist yet. `version` is the version the call
 * created before it refused, else null.
 */
export class ProtectedLabelError extends FutureAGIError {
  readonly skillId: string | null;
  readonly labels: readonly string[];
  readonly releaseRevision: number | null;
  readonly version: number | null;

  constructor(
    skillId: string | null,
    labels: readonly string[],
    releaseRevision: number | null,
    version: number | null = null,
  ) {
    super(
      `Label(s) ${quoted(labels)} are protected on this skill and can be moved only through a reviewed release request. ` +
        "No label was changed." +
        (version !== null
          ? ` Version ${version} was created without labels; tags sent with the push were applied.`
          : "") +
        (skillId === null
          ? " To start, push with create_version / createVersion (no labels), then request the release."
          : "") +
        ` ${RELEASE_POINTER}`,
    );
    this.skillId = skillId;
    this.labels = Object.freeze([...labels]);
    this.releaseRevision = releaseRevision;
    this.version = version;
  }
}

/** The skill's release revision is not the one the caller expected. Nothing was written. */
export class StaleReleaseRevisionError extends FutureAGIError {
  readonly expected: number;
  readonly current: number;

  constructor(expected: number, current: number) {
    super(`The skill's release revision is ${current}, not the expected ${expected}. Nothing was written.`);
    this.expected = expected;
    this.current = current;
  }
}

/** No skill, or more than one skill, has exactly this name (`matches` is how many did). Nothing was written. */
export class SkillNotFoundError extends FutureAGIError {
  readonly skillName: string;
  readonly matches: number;

  constructor(skillName: string, matches: number) {
    super(
      matches === 0
        ? `No skill is named '${skillName}'. Nothing was written.`
        : `${matches} skills are named '${skillName}'. Nothing was written.`,
    );
    this.skillName = skillName;
    this.matches = matches;
  }
}

/**
 * The push landed on a different skill than the one named. No label was moved. `unchanged` is true when the push
 * returned an existing version (identical files) instead of creating `version`.
 */
export class SkillMismatchError extends FutureAGIError {
  readonly expectedName: string;
  readonly skillId: string;
  readonly skillName: string;
  readonly version: number;
  readonly unchanged: boolean;

  constructor(expectedName: string, skillId: string, skillName: string, version: number, unchanged: boolean) {
    super(
      `The files were pushed to skill '${skillName}' (${skillId}), not '${expectedName}'; ` +
        (unchanged
          ? `the push returned existing version ${version} and tags sent with the push were applied.`
          : `version ${version} was created and tags sent with the push were applied.`) +
        " No label was moved.",
    );
    this.expectedName = expectedName;
    this.skillId = skillId;
    this.skillName = skillName;
    this.version = version;
    this.unchanged = unchanged;
  }
}

/**
 * Some labels moved and then one did not. `applied` moved; `failedLabel` and the labels after it were not confirmed.
 * When `outcomeUnknown` is true the request for `failedLabel` got no answer that settles it (no response, a response
 * that could not be read, or a server error status) and may have been applied: read the skill before retrying.
 * `outcomeUnknown` is false when the server answered 3xx or 4xx (including a redirect the runtime hides, thrown as
 * RedirectNotFollowedError), or when the SDK stopped before sending the request because the client's scope (base URL,
 * credentials or workspace) or the query changed: that request was not sent. `releaseRevision` is the revision after
 * the last confirmed move. The original error is the `cause`.
 */
export class PartialLabelUpdateError extends FutureAGIError {
  readonly skillId: string;
  readonly version: number;
  readonly applied: readonly string[];
  readonly failedLabel: string;
  readonly releaseRevision: number;
  readonly outcomeUnknown: boolean;

  constructor(
    skillId: string,
    version: number,
    applied: readonly string[],
    failedLabel: string,
    releaseRevision: number,
    outcomeUnknown: boolean,
    cause: unknown,
  ) {
    const moved = applied.length ? quoted(applied) : "none";
    super(
      outcomeUnknown
        ? `The outcome of moving label '${failedLabel}' is unknown; labels already moved: ${moved}. ` +
            "Read the skill before retrying."
        : `Moving label '${failedLabel}' failed; labels already moved: ${moved}. Later labels were not tried.`,
    );
    this.skillId = skillId;
    this.version = version;
    this.applied = Object.freeze([...applied]);
    this.failedLabel = failedLabel;
    this.releaseRevision = releaseRevision;
    this.outcomeUnknown = outcomeUnknown;
    this.cause = cause;
  }
}

// ---- local checks: a failure throws RangeError before any request (Python raises ValueError) ----
// Message texts match the Python SDK's, with camelCase field and method names.

const MAX_SAFE_INT = Number.MAX_SAFE_INTEGER; // 2^53 - 1, the largest integer both SDKs read exactly

/**
 * Throws the RangeError for a failed local check.
 *
 * By design, a non-string or an explicit null where a string is expected (the name, a label, a tag, a note, a digest
 * or an evidence id) gets that field's format message: Python's "must be a plain str" text exists only because Python
 * also refuses str subclasses (its exact-string rule), which JavaScript does not have. File paths and contents use
 * Python's texts as they are.
 */
function invalid(message: string): never {
  throw new RangeError(message);
}

function charCount(value: string): number {
  return Array.from(value).length; // code points, as the server counts them
}

/** The entry at `index` when the array holds it itself, else undefined (a hole, or an index a prototype supplies). */
function ownEntry(list: readonly unknown[], index: number): unknown {
  return Object.prototype.hasOwnProperty.call(list, index) ? list[index] : undefined;
}

export function checkName(name: unknown): string {
  if (typeof name !== "string" || name.length > NAME_MAX || !NAME.test(name)) {
    return invalid(
      `name must be lowercase letters and digits separated by single hyphens, at most ${NAME_MAX} characters`,
    );
  }
  return name;
}

/**
 * Checked in order: a list, not empty, at most 20, each label's pattern, then no repeats. The length is read once and
 * every index below it is read once, holes included (a hole, or an index only the prototype supplies, is refused),
 * into a dense frozen copy that is the only value used afterwards. A message names the index, never the rejected value.
 */
export function checkLabels(labels: unknown): readonly string[] {
  if (!Array.isArray(labels)) return invalid("labels must be a list of label names");
  const length = labels.length;
  if (length === 0) return invalid("labels must name at least one label");
  if (length > MAX_LABELS) return invalid(`at most ${MAX_LABELS} labels can be set at once`);
  const checked: string[] = [];
  for (let i = 0; i < length; i++) {
    const label: unknown = ownEntry(labels, i);
    if (typeof label !== "string" || !LABEL.test(label) || label === "latest") {
      return invalid(
        `labels[${i}] is not a valid label: use 1-40 lowercase letters, digits` +
          " or hyphens, starting with a letter or digit; 'latest' is reserved",
      );
    }
    checked.push(label);
  }
  if (new Set(checked).size !== checked.length) return invalid("labels must not repeat");
  return Object.freeze(checked);
}

/** An integer from 1 to 2^53 - 1. */
export function checkVersion(version: unknown): number {
  if (typeof version !== "number" || !Number.isSafeInteger(version) || version < 1) {
    return invalid(`version must be an integer from 1 to ${MAX_SAFE_INT}`);
  }
  return version;
}

/** Omitted (undefined or null), or an integer from 0 to 2^53 - 1. */
export function checkRevision(revision: unknown): number | undefined {
  if (revision === undefined || revision === null) return undefined;
  if (typeof revision !== "number" || !Number.isSafeInteger(revision) || revision < 0) {
    return invalid(`expectedReleaseRevision must be an integer from 0 to ${MAX_SAFE_INT}`);
  }
  return revision;
}

export function checkDigest(digest: unknown): string | undefined {
  if (digest === undefined || digest === null) return undefined;
  if (typeof digest !== "string" || !DIGEST.test(digest)) {
    return invalid("expectedDigest must look like 'sha256:' followed by 64 hex digits");
  }
  return digest;
}

/** Omitted gives "". An explicit null is refused like any other non-string. */
export function checkNote(note: unknown, max: number, field: string): string {
  if (note === undefined) return "";
  if (typeof note !== "string" || charCount(note) > max) {
    return invalid(`${field} must be a string of at most ${max} characters`);
  }
  return note;
}

/** A canonical hyphenated UUID (8-4-4-4-12 hex digits, either case), nothing else. */
export function checkEvidence(runId: unknown): string | undefined {
  if (runId === undefined || runId === null) return undefined;
  if (typeof runId !== "string" || !UUID.test(runId)) {
    return invalid("evidenceRunId must be a UUID written as 8-4-4-4-12 hexadecimal digits");
  }
  return runId;
}

/**
 * The length is read once and every index below it is read once, holes included (a hole, or an index only the
 * prototype supplies, is refused), into a dense copy of checked records. Checked in order, as in Python: the record's
 * shape (exactly `path` and `content`), the path is a string, the path is not empty, the content is a string, the
 * path does not repeat. A message names the index, never the rejected path or content.
 */
function checkFiles(files: unknown): SkillFile[] {
  const length = Array.isArray(files) ? files.length : 0;
  if (!Array.isArray(files) || length === 0) {
    return invalid("files must be a non-empty list of {'path', 'content'} items");
  }
  const seen = new Set<string>();
  const checked: SkillFile[] = [];
  for (let i = 0; i < length; i++) {
    const file: unknown = ownEntry(files, i);
    if (!isRecord(file)) return invalid(`files[${i}] must be exactly {'path': str, 'content': str}`);
    const keys = Object.keys(file);
    if (keys.length !== 2 || !keys.includes("path") || !keys.includes("content")) {
      return invalid(`files[${i}] must be exactly {'path': str, 'content': str}`);
    }
    // Each field is read once, so the value checked is the value sent.
    const path: unknown = file.path;
    const content: unknown = file.content;
    if (typeof path !== "string") return invalid(`files[${i}].path must be a plain str`);
    if (path === "") return invalid(`files[${i}].path must not be empty`);
    if (typeof content !== "string") return invalid(`files[${i}].content must be a plain str`);
    if (seen.has(path)) return invalid(`files[${i}].path repeats an earlier path`);
    seen.add(path);
    checked.push({ path, content });
  }
  return checked;
}

/**
 * The length is read once and every index below it is read once, holes included (a hole, or an index only the
 * prototype supplies, is refused), into a dense copy.
 */
function checkTags(tags: unknown): string[] | undefined {
  if (tags === undefined || tags === null) return undefined;
  if (!Array.isArray(tags)) return invalid("tags must be a list of tag names or None");
  const length = tags.length;
  if (length > MAX_TAGS) return invalid(`at most ${MAX_TAGS} tags are allowed`);
  const checked: string[] = [];
  for (let i = 0; i < length; i++) {
    const tag: unknown = ownEntry(tags, i);
    if (typeof tag !== "string" || !TAG.test(tag)) {
      return invalid(
        `tags[${i}] is not a valid tag: use 1-40 lowercase letters, digits, dots,` +
          " underscores or hyphens, starting with a letter or digit",
      );
    }
    checked.push(tag);
  }
  return checked;
}

/** Omitted gives false. An explicit null is refused like any other non-boolean. */
function checkAcknowledge(value: unknown): boolean {
  if (value === undefined) return false;
  if (typeof value !== "boolean") return invalid("acknowledgeWarnings must be True or False");
  return value;
}

export interface PushParams {
  expectedDigest?: string;
  note?: string;
  tags?: string[];
  acknowledgeWarnings?: boolean;
  evidenceRunId?: string;
}

export const PUSH_OPTIONS = ["expectedDigest", "note", "tags", "acknowledgeWarnings", "evidenceRunId"] as const;
export const SET_LABELS_OPTIONS = [
  "version",
  "labels",
  "expectedReleaseRevision",
  "expectedDigest",
  "note",
  "evidenceRunId",
] as const;
export const PUBLISH_OPTIONS = [...PUSH_OPTIONS, "labels", "expectedReleaseRevision", "labelNote"] as const;

/**
 * A copy of the caller's params object holding only its own enumerable keys, each read once. Omitted (undefined)
 * gives an empty object. Anything but an object, or a key the method does not declare (for example a transport
 * option such as `extraBody` or `maxRetries`), throws RangeError before any request. Only the copy is read
 * afterwards, so inherited properties and getters cannot change a value between its check and its use.
 */
export function checkOptions<K extends string>(params: unknown, allowed: readonly K[]): Partial<Record<K, unknown>> {
  if (params === undefined) return {};
  if (!isRecord(params)) return invalid("options must be an object");
  const known: readonly string[] = allowed;
  const copy: Record<string, unknown> = {};
  for (const key of Object.keys(params)) {
    if (!known.includes(key)) return invalid(`unknown option '${key}'`);
    copy[key] = params[key];
  }
  return copy as Partial<Record<K, unknown>>;
}

/**
 * The checked push body, keys in a fixed order: files, note, labels, acknowledge_warnings, then tags,
 * expected_digest, expected_release_revision and evidence_run_id when present. Labels are never sent with a push:
 * they move afterwards, one checked request each. `evidenceRunId` is always checked, but sent only when
 * `sendEvidence` is true.
 */
export function pushBody(
  files: unknown,
  params: Partial<Record<(typeof PUSH_OPTIONS)[number], unknown>>,
  options: { expectedReleaseRevision?: number; sendEvidence: boolean },
): Record<string, unknown> & { files: SkillFile[] } {
  const checked = checkFiles(files);
  const note = checkNote(params.note, PUSH_NOTE_MAX, "note");
  const acknowledge = checkAcknowledge(params.acknowledgeWarnings);
  const tags = checkTags(params.tags);
  const expectedDigest = checkDigest(params.expectedDigest);
  const evidenceRunId = checkEvidence(params.evidenceRunId);
  const body: Record<string, unknown> & { files: SkillFile[] } = {
    files: checked,
    note,
    labels: [],
    acknowledge_warnings: acknowledge,
  };
  if (tags !== undefined) body.tags = tags; // omitted keeps the skill's current tags
  if (expectedDigest !== undefined) body.expected_digest = expectedDigest;
  if (options.expectedReleaseRevision !== undefined) body.expected_release_revision = options.expectedReleaseRevision;
  if (options.sendEvidence && evidenceRunId !== undefined) body.evidence_run_id = evidenceRunId;
  return body;
}

// ---- SKILL.md frontmatter name: fails closed ----

const FENCE = /^---[ \t]*$/;
const BYTE_ORDER_MARK = 0xfeff;
// Non-string YAML scalars, matched against the whole unquoted value: null and booleans in any case, integers
// (decimal, 0x, 0o, 0b; sign and underscores allowed) and floats (exponents, .inf, .nan).
const YAML_NULL_OR_BOOL = /^(?:~|null|true|false|yes|no|on|off)$/i;
const YAML_INT = /^[-+]?(?:[0-9][0-9_]*|0x[0-9a-f_]+|0o[0-7_]+|0b[01_]+)$/i;
const YAML_FLOAT = /^[-+]?(?:\.[0-9][0-9_]*|[0-9][0-9_]*(?:\.[0-9_]*)?)(?:e[-+]?[0-9]+)?$/i;
const YAML_SPECIAL_FLOAT = /^(?:[-+]?\.inf|\.nan)$/i;
const FRONTMATTER_MAX_BYTES = 64 * 1024;
const TOO_LARGE = "SKILL.md frontmatter is larger than 64 KiB";
const UNREADABLE =
  "SKILL.md must start with a '---' frontmatter block that has exactly one top-level 'name' key equal to the skill name";

function isSeparator(code: number): boolean {
  return code === 0x20 || code === 0x09; // YAML separation whitespace: space and tab only
}

/**
 * Whitespace other than space and tab (Unicode and JavaScript whitespace), by code point so no source line holds it
 * raw: VT, FF, FS, GS, RS, US, NEL, NBSP, OGHAM SPACE MARK, U+2000-U+200A, LINE and PARAGRAPH SEPARATOR, NARROW
 * NBSP, MEDIUM MATHEMATICAL SPACE, IDEOGRAPHIC SPACE and the byte order mark.
 */
function isOtherSpace(code: number): boolean {
  return (
    code === 0x0b ||
    code === 0x0c ||
    (code >= 0x1c && code <= 0x1f) ||
    code === 0x85 ||
    code === 0xa0 ||
    code === 0x1680 ||
    (code >= 0x2000 && code <= 0x200a) ||
    code === 0x2028 ||
    code === 0x2029 ||
    code === 0x202f ||
    code === 0x205f ||
    code === 0x3000 ||
    code === 0xfeff
  );
}

/** `text` without leading and trailing space and tab; nothing else is trimmed. */
function stripSeparators(text: string): string {
  let start = 0;
  let end = text.length;
  while (start < end && isSeparator(text.charCodeAt(start))) start++;
  while (end > start && isSeparator(text.charCodeAt(end - 1))) end--;
  return text.slice(start, end);
}

/** Whether `text` starts or ends with whitespace other than space and tab. */
function edgedByOtherSpace(text: string): boolean {
  return text !== "" && (isOtherSpace(text.charCodeAt(0)) || isOtherSpace(text.charCodeAt(text.length - 1)));
}

/** `text` without any leading or trailing whitespace, space, tab or other. */
function stripAnySpace(text: string): string {
  let start = 0;
  let end = text.length;
  const space = (code: number) => isSeparator(code) || isOtherSpace(code);
  while (start < end && space(text.charCodeAt(start))) start++;
  while (end > start && space(text.charCodeAt(end - 1))) end--;
  return text.slice(start, end);
}

/**
 * The frontmatter block's lines, opening fence through closing fence, read from `content` starting at index `start`
 * one line at a time (CRLF, CR and LF each end a line, and count as one LF byte). Reading stops at the closing fence,
 * so the body after it is never scanned or split, and stops as soon as the block passes 64 KiB in UTF-8 (a lone
 * surrogate counts 3 bytes, as Python counts a lone surrogate code point): a larger block throws TOO_LARGE, even when
 * it has no closing fence. A first line that is not a fence throws UNREADABLE before any size check, however long it
 * is; no closing fence within the limit throws UNREADABLE too.
 */
function frontmatterLines(content: string, start: number): string[] {
  const lines: string[] = [];
  let bytes = 0;
  let at = start;
  let from = start;
  // Fence first: a long first line that is not a fence means no frontmatter, not a large one.
  const tooLarge = (): never =>
    invalid(lines.length === 0 && !FENCE.test(content.slice(from, at)) ? UNREADABLE : TOO_LARGE);
  for (;;) {
    if (lines.length) bytes += 1; // the LF before this line
    if (bytes > FRONTMATTER_MAX_BYTES) tooLarge();
    from = at;
    while (at < content.length) {
      const code = content.charCodeAt(at);
      if (code === 0x0a || code === 0x0d) break;
      if (code < 0x80) bytes += 1;
      else if (code < 0x800) bytes += 2;
      else if (code >= 0xd800 && code <= 0xdbff && at + 1 < content.length) {
        const low = content.charCodeAt(at + 1);
        if (low >= 0xdc00 && low <= 0xdfff) {
          bytes += 4;
          at++;
        } else bytes += 3;
      } else bytes += 3;
      at++;
      if (bytes > FRONTMATTER_MAX_BYTES) tooLarge();
    }
    const line = content.slice(from, at);
    const ended = at < content.length;
    if (content.charCodeAt(at) === 0x0d && content.charCodeAt(at + 1) === 0x0a) at += 2;
    else if (ended) at += 1;
    lines.push(line);
    if (lines.length === 1) {
      if (!FENCE.test(line)) invalid(UNREADABLE);
    } else if (FENCE.test(line)) {
      return lines;
    }
    if (!ended) invalid(UNREADABLE); // the content ended before a closing fence
  }
}

const KEY_INDICATORS = "?{}[],&*!|>%@`<:#";
// The first characters of a quoted scalar, a flow collection or a node property (tag or anchor).
const VALUE_OPENERS = `"'[{!&`;

interface Entry {
  /** The key as YAML reads it: the text between the quotes, or the plain text before the colon, never trimmed. */
  key: string;
  /** The key spelled exactly name, "name" or 'name' with the colon right after it. */
  isName: boolean;
  /** The key would read as name if whitespace around it, or before the colon, were dropped. */
  nearName: boolean;
  /** The text after the colon. */
  rest: string;
}

/**
 * A column-0 key and the text after its colon, found in one left-to-right scan, or null when the line is not a
 * plain `key: value` line: other quoting (escapes, backslashes, doubled quotes), flow, explicit, anchor, alias, tag,
 * merge or directive keys, a key starting with whitespace other than space and tab, a plain key whose text before the
 * colon holds a comment (" #" or a tab and "#"), or a key, plain or quoted, whose colon is not followed by space, tab
 * or the end of the line.
 */
function topLevelKey(line: string): Entry | null {
  const first = line.charAt(0);
  let key: string;
  let gap: string; // between the key and its colon
  let colon: number;
  if (first === '"' || first === "'") {
    const close = line.indexOf(first, 1);
    if (close < 0) return null;
    key = line.slice(1, close);
    if (key.includes("\\")) return null;
    colon = close + 1;
    while (colon < line.length && isSeparator(line.charCodeAt(colon))) colon++;
    if (line.charAt(colon) !== ":") return null;
    gap = line.slice(close + 1, colon);
  } else {
    if (first === "" || KEY_INDICATORS.includes(first) || isOtherSpace(line.charCodeAt(0))) return null;
    colon = line.indexOf(":");
    if (colon < 0) return null;
    key = line.slice(0, colon);
    // YAML reads the rest of the line after " #" (or a tab and "#") as a comment, so this is not a key.
    if (key.includes(" #") || key.includes("\t#")) return null;
    gap = "";
  }
  // The colon must be followed by space, tab or the end of the line (else YAML reads one scalar), for plain and
  // quoted keys alike.
  if (colon + 1 < line.length && !isSeparator(line.charCodeAt(colon + 1))) return null;
  const isName = key === "name" && gap === "";
  const nearName = !isName && stripAnySpace(key) === "name";
  return { key, isName, nearName, rest: line.slice(colon + 1) };
}

/** Whether `text` is empty or a comment: separation whitespace, then '#'. */
function onlyComment(text: string): boolean {
  const value = stripSeparators(text);
  return value === "" || value.startsWith("#");
}

/** Whether a plain scalar is one YAML reads as null, a boolean or a number rather than a string. */
function isNonStringScalar(plain: string): boolean {
  return (
    YAML_NULL_OR_BOOL.test(plain) || YAML_INT.test(plain) || YAML_FLOAT.test(plain) || YAML_SPECIAL_FLOAT.test(plain)
  );
}

/**
 * The value of a single-line `name:` entry as YAML would read it, or null when it may read as something else.
 * Only space and tab are trimmed; other whitespace at either edge of the value refuses it.
 */
function nameValue(rest: string): string | null {
  const value = stripSeparators(rest);
  if (value === "") return null;
  const first = value.charAt(0);
  if (first === '"' || first === "'") {
    const close = value.indexOf(first, 1);
    if (close < 0) return null;
    const inner = value.slice(1, close);
    if (first === '"' && inner.includes("\\")) return null;
    if (!onlyComment(value.slice(close + 1))) return null; // includes a doubled '' inside single quotes
    return inner;
  }
  let cut = value.length;
  for (let i = 1; i < value.length; i++) {
    if (value.charAt(i) === "#" && isSeparator(value.charCodeAt(i - 1))) {
      cut = i;
      break;
    }
  }
  const plain = stripSeparators(value.slice(0, cut));
  if (plain === "" || edgedByOtherSpace(plain)) return null;
  // Checked against the skill-name pattern first, so the scalar forms only ever see at most 64 characters.
  if (plain.length > NAME_MAX || !NAME.test(plain) || isNonStringScalar(plain)) return null;
  return plain;
}

/**
 * False when a value starts with a tag or an anchor, or opens a quoted scalar or flow collection that this line does
 * not close. Fails closed: a value that starts with a tag or an anchor is refused even when it ends on this line (for
 * example `!!str x`, `&m x` or `!!str "One line."`), and a value that starts with a quote is accepted only when the
 * whole value is that one quoted scalar, optionally followed by a comment.
 */
function endsOnLine(rest: string): boolean {
  const value = stripSeparators(rest);
  if (value.startsWith("!") || value.startsWith("&")) return false; // a node property: its value may span later lines
  if (value.startsWith('"')) return /^"(?:[^"\\]|\\.)*"[ \t]*(?:#.*)?$/.test(value);
  if (value.startsWith("'")) return /^'(?:[^']|'')*'[ \t]*(?:#.*)?$/.test(value);
  if (!value.startsWith("[") && !value.startsWith("{")) return true;
  let depth = 0;
  let quote: string | null = null;
  for (let i = 0; i < value.length; i++) {
    const ch = value[i];
    if (quote !== null) {
      if (quote === '"' && ch === "\\") i++;
      else if (ch === quote) quote = null;
    } else if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (ch === "[" || ch === "{") {
      depth++;
    } else if (ch === "]" || ch === "}") {
      depth--;
      if (depth === 0) return /^[ \t]*(?:#.*)?$/.test(value.slice(i + 1));
    }
  }
  return false;
}

/** Whether `text` starts with a block sequence indicator: '-' followed by space, tab or the end of the text. */
function startsWithItem(text: string): boolean {
  return text.charAt(0) === "-" && (text.length === 1 || isSeparator(text.charCodeAt(1)));
}

/** A line's value part: space and tab at its edges stripped, then any block sequence indicators and their spaces. */
function valuePart(line: string): string {
  let value = stripSeparators(line);
  while (startsWithItem(value)) value = stripSeparators(value.slice(1));
  return value;
}

/** A blank or comment line: only space and tab count as blank. */
function blankOrComment(line: string): boolean {
  return onlyComment(line);
}

// Line breaks a YAML or Python line split may honour beyond CR and LF.
// VT, FF, FS, GS, RS, NEL, LINE SEPARATOR, PARAGRAPH SEPARATOR, by code point so no source line holds them raw.
const OTHER_BREAK_CODES: ReadonlySet<number> = new Set([0x0b, 0x0c, 0x1c, 0x1d, 0x1e, 0x85, 0x2028, 0x2029]);

function hasOtherBreak(line: string): boolean {
  for (let i = 0; i < line.length; i++) if (OTHER_BREAK_CODES.has(line.charCodeAt(i))) return true;
  return false;
}

/**
 * The skill name in the SKILL.md frontmatter, read before any request. The server picks the skill from that
 * frontmatter, so anything this cannot read exactly throws RangeError rather than being skipped: not exactly one
 * SKILL.md, no block or an unterminated block, line breaks other than CR/LF in the block, a mapping that does not
 * start at column 0, a top-level key that is explicit, tagged, anchored, an alias, a flow collection or quoted with a
 * backslash, a key (plain or quoted) whose colon is not followed by space, tab or the end of the line, a plain key
 * whose text before the colon holds " #" or a tab and "#", a top-level inline value that starts with a tag or an
 * anchor (refused even when it ends on its line, such as `description: !!str x`) or continues past its line in quotes
 * or brackets, a top-level key with no value on its line whose next line that is not blank or a comment (indented, or
 * a column-0 `- ` item) starts, past any `- ` indicators, with a tag or an anchor (refused even when that line closes
 * it, such as `  - !!str Read`), or with a quote, '[' or '{' that does not close on that line (a quote counts as closed
 * only when the whole rest of the line is that one quoted scalar and an optional comment, so a quoted nested key such
 * as `  "x-key": v` is refused), zero or several
 * `name` keys (a key counts only when it is exactly `name`, `"name"` or `'name'` with the colon right after it), a
 * key that would read as `name` if whitespace around it or before its colon were dropped, a name continued on a
 * later indented line, a name with whitespace other than space and tab at its edges, a name YAML reads as null, a
 * boolean or a number, or a name that is not a valid skill name. A block (opening fence through closing fence) larger
 * than 64 KiB in UTF-8 is refused: the content is read one line at a time only up to the closing fence, and reading
 * stops as soon as the block passes 64 KiB, so the body after the block is never scanned or split, and an oversized
 * block without a closing fence is refused as too large. One leading byte order mark is ignored; CRLF and CR are read
 * as LF. Each line is scanned once. Messages never quote the file's content.
 */
export function frontmatterName(files: readonly SkillFile[]): string {
  const roots = files.filter((file) => file.path === "SKILL.md");
  if (roots.length !== 1) invalid("files must contain exactly one SKILL.md");
  const content = roots[0].content;
  const lines = frontmatterLines(content, content.charCodeAt(0) === BYTE_ORDER_MARK ? 1 : 0);
  const end = lines.length - 1; // the closing fence
  for (let i = 0; i <= end; i++) if (hasOtherBreak(lines[i])) invalid(UNREADABLE);
  let value: string | null = null;
  let names = 0;
  let keyed = false;
  let awaitingContinuation = false; // the last key was name: an indented next line would continue its value
  let pendingValue = false; // the last key had no value on its line: an indented or item next line holds it
  for (let i = 1; i < end; i++) {
    const line = lines[i];
    if (blankOrComment(line)) continue;
    const indented = isSeparator(line.charCodeAt(0));
    const item = startsWithItem(line);
    if (indented && awaitingContinuation) invalid(UNREADABLE); // the name continues on this line
    // The first line below a key with no value on its own line, when indented or a column-0 item, holds that
    // value: one that starts with a tag or an anchor, or opens a quote or a flow collection it does not close on this
    // line, may span lines and hide later keys.
    if (pendingValue && (indented || item)) {
      const part = valuePart(line);
      if (part !== "" && VALUE_OPENERS.includes(part.charAt(0)) && !endsOnLine(part)) invalid(UNREADABLE);
    }
    awaitingContinuation = false;
    pendingValue = false;
    if (indented || item) {
      if (!keyed) invalid(UNREADABLE); // content before the first column-0 key: the mapping is not at column 0
      continue;
    }
    const entry = topLevelKey(line);
    if (entry === null || entry.nearName || !endsOnLine(entry.rest)) invalid(UNREADABLE);
    keyed = true;
    pendingValue = onlyComment(entry.rest);
    if (!entry.isName) continue;
    if (++names > 1) invalid(UNREADABLE);
    value = nameValue(entry.rest);
    if (value === null) invalid(UNREADABLE);
    awaitingContinuation = true;
  }
  if (names !== 1 || value === null || value.length > NAME_MAX || !NAME.test(value)) return invalid(UNREADABLE);
  return value;
}

/** Throws RangeError unless the SKILL.md frontmatter names exactly `name`. The message never quotes the file. */
export function checkFrontmatterName(files: readonly SkillFile[], name: string): void {
  if (frontmatterName(files) !== name) invalid(`SKILL.md does not name the skill '${name}'`);
}

// ---- response checks: raw JSON, never coerced; details match the Python SDK's ----

function contractError(detail: string): never {
  throw new ResponseValidationError(detail);
}

function isText(value: unknown): value is string {
  return typeof value === "string" && value !== "";
}

/**
 * The one wire-number rule both SDKs use: a JSON number is an integer when its value is integral and within
 * +-(2^53 - 1), however it is spelled (5, 5.0 and 5e0 are all 5). Booleans and strings are never numbers.
 */
function isIntFrom(value: unknown, min: number): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= min;
}

function hasOwn(record: Record<string, unknown>, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(record, key);
}

/**
 * The result of one write-path response, read from the raw body before any unwrapping. A body that is an object
 * with a `status` field that is not exactly true is a failure, whatever its `result` holds; `what` names the call.
 * Otherwise an object's `result` is returned when it has one, else the body itself.
 */
export function envelopeResult(raw: unknown, what: string): unknown {
  if (!isRecord(raw)) return raw;
  if (hasOwn(raw, "status") && raw.status !== true) return contractError(`${what} answered with a failure status`);
  return hasOwn(raw, "result") ? raw.result : raw;
}

/** One skill's write state, from one summary object. */
export interface SkillState {
  readonly skillId: string;
  readonly name: string;
  readonly releaseRevision: number;
  readonly protectedLabels: ReadonlySet<string>;
  readonly labels: ReadonlyMap<string, number>;
  readonly latestVersion: number | null;
}

/**
 * One skill's write state, from one summary object. `latest_version` must be present: null or an integer >= 1
 * (a missing key throws).
 */
export function skillState(raw: unknown): SkillState {
  if (!isRecord(raw)) return contractError("skill is not an object");
  const skillId: unknown = raw.id;
  const name: unknown = raw.name;
  if (!isText(skillId)) return contractError("skill id is missing");
  if (!UUID.test(skillId)) return contractError("skill id is not a UUID"); // checked before it is used in a URL
  if (!isText(name)) return contractError("skill name is missing");
  const releaseRevision: unknown = raw.release_revision;
  if (!isIntFrom(releaseRevision, 0)) {
    return contractError("skill release_revision is missing or not an integer");
  }
  const protectedNames: unknown = raw.protected_label_names;
  if (!Array.isArray(protectedNames) || !protectedNames.every((label: unknown) => isText(label))) {
    return contractError("skill protected_label_names is missing or not a list of names");
  }
  const protectedLabels = new Set<string>(protectedNames as string[]);
  const labelItems: unknown = raw.labels;
  if (!Array.isArray(labelItems)) return contractError("skill labels is missing or not a list");
  const labels = new Map<string, number>();
  for (const entry of labelItems as unknown[]) {
    if (!isRecord(entry)) return contractError("skill label is not an object");
    const labelName: unknown = entry.name;
    const labelVersion: unknown = entry.version;
    if (!isText(labelName) || !isIntFrom(labelVersion, 1) || labels.has(labelName)) {
      return contractError("skill label has no valid name and version");
    }
    labels.set(labelName, labelVersion);
  }
  if (!("latest_version" in raw)) return contractError("skill latest_version is not null or an integer");
  const latest: unknown = raw.latest_version;
  let latestVersion: number | null = null;
  if (latest !== null) {
    if (!isIntFrom(latest, 1)) return contractError("skill latest_version is not null or an integer");
    latestVersion = latest;
  }
  return { skillId, name, releaseRevision, protectedLabels, labels, latestVersion };
}

/**
 * The pushed version, from a push result. Checks only the fields it returns, not the skill's label state, in order:
 * release_revision, unchanged, version, version.number, version.digest, skill, skill.id (present, then a UUID),
 * skill.name.
 */
export function pushedVersion(raw: unknown): SkillVersion {
  if (!isRecord(raw)) return contractError("push result is not an object");
  const releaseRevision: unknown = raw.release_revision;
  const unchanged: unknown = raw.unchanged;
  const version: unknown = raw.version;
  if (!isIntFrom(releaseRevision, 0)) {
    return contractError("push release_revision is missing or not an integer");
  }
  if (typeof unchanged !== "boolean") return contractError("push unchanged is missing or not a boolean");
  if (!isRecord(version)) return contractError("push version is missing");
  const number: unknown = version.number;
  const digest: unknown = version.digest;
  if (!isIntFrom(number, 1)) return contractError("push version number is missing or not an integer");
  if (typeof digest !== "string" || !DIGEST.test(digest)) {
    return contractError("push version digest is missing or malformed");
  }
  const skill: unknown = raw.skill;
  if (!isRecord(skill)) return contractError("push skill is missing");
  const skillId: unknown = skill.id;
  const name: unknown = skill.name;
  if (!isText(skillId)) return contractError("push skill id is missing");
  if (!UUID.test(skillId)) return contractError("skill id is not a UUID");
  if (!isText(name)) return contractError("push skill name is missing");
  checkReturnedName(name); // with the requested name's grammar, before any message can quote it
  return Object.freeze({ skillId, name, number, digest, unchanged, releaseRevision });
}

/**
 * Throws ResponseValidationError unless the skill name a push returned is a valid skill name (the pattern and length
 * a requested name must have). Checked before the name goes into SkillMismatchError, so a malformed name never
 * reaches any message: this message does not hold it either.
 */
export function checkReturnedName(name: string): void {
  if (name.length > NAME_MAX || !NAME.test(name)) contractError("push skill name is not a valid skill name");
}

/** The release revision after one label request, which must echo the requested label and version. */
export function labelRevision(raw: unknown, label: string, version: number): number {
  if (!isRecord(raw)) return contractError("label result is not an object");
  if (raw.name !== label || raw.version !== version) {
    return contractError("label result does not name the requested label and version");
  }
  const revision: unknown = raw.release_revision;
  if (!isIntFrom(revision, 0)) return contractError("label release_revision is missing or not an integer");
  return revision;
}

/**
 * The items of list page `page` on the write path and whether it is the last page. The page must be an object with
 * a `results` list, an integer `total_pages` >= 0 and an integer `page` >= 0 equal to the page requested (a repeated or
 * misnumbered page throws); a page past `total_pages` must be empty and a page before it must not be. Anything else
 * throws rather than reading as "no skill". An empty page, or page `total_pages`, is the last. Checked in order:
 * object, results, total_pages, page, then the page against total_pages.
 */
export function listPage(raw: unknown, page: number): { items: readonly unknown[]; last: boolean } {
  if (!isRecord(raw)) return contractError("skill list page is not an object");
  const items: unknown = raw.results;
  const total: unknown = raw.total_pages;
  const echoed: unknown = raw.page;
  if (!Array.isArray(items)) return contractError("skill list page has no results list");
  if (!isIntFrom(total, 0)) return contractError("skill list page has no valid total_pages");
  if (!isIntFrom(echoed, 0)) return contractError("skill list page has no valid page number");
  if (echoed !== page) return contractError(`skills list returned page ${echoed} for page ${page}`);
  if (items.length && page > total) return contractError("skill list page is past total_pages");
  if (!items.length && page < total) return contractError("skill list page is empty before total_pages");
  return { items: items as unknown[], last: page >= total || !items.length };
}

/** Whether a list item is the skill named exactly `name`. An item that is not an object with a string name throws. */
export function isNamed(item: unknown, name: string): boolean {
  if (!isRecord(item) || typeof item.name !== "string") return contractError("skill list item has no name");
  return item.name === name;
}

/**
 * For `setLabels`: split requested labels, in order: already at `version`, protected (and not already there), and
 * the rest. A label already at `version` is unchanged even when protected: nothing is written for it. `publish`
 * refuses every protected label before this split.
 */
export function classify(
  state: SkillState,
  version: number,
  labels: readonly string[],
): { unchanged: string[]; protectedLabels: string[]; direct: string[] } {
  const unchanged: string[] = [];
  const protectedLabels: string[] = [];
  const direct: string[] = [];
  for (const label of labels) {
    if (state.labels.get(label) === version) unchanged.push(label);
    else if (state.protectedLabels.has(label)) protectedLabels.push(label);
    else direct.push(label);
  }
  return { unchanged, protectedLabels, direct };
}
