/** Masking for text the SDK shows: credentials out, plain text only. */

import { keyParamName, spellings } from "./key-headers";

/** Known key values shorter than this are not looked for: a shorter string would match unrelated text. */
const MIN_KEY_LENGTH = 4;
/** A word that holds this many characters of a known key, in a row, is masked: no part of a key is shown. */
const KEY_FRAGMENT = 4;
/** A shorter word is masked when a known key starts or ends with it. */
const KEY_EDGE = 3;

const MASK = "[masked]";

/**
 * `text` as one line of plain text: compatibility forms folded (NFKC, so full-width letters read as ASCII); OSC, CSI,
 * DCS and other escape sequences, C0 and C1 control characters and format characters (zero-width, soft hyphen, bidi
 * controls) removed; HTML-like tags and Markdown marks (links as their text and target, backticks, asterisks, angle
 * brackets, heading marks) removed; whitespace runs folded to one space.
 */
export function plainText(text: string): string {
  return text
    .normalize("NFKC")
    .replace(/\u001b\][^\u0007\u001b\u009c]*(?:\u0007|\u001b\\|\u009c)?/gu, "") // OSC
    .replace(/\u009d[^\u0007\u001b\u009c]*(?:\u0007|\u001b\\|\u009c)?/gu, "") // OSC, 8-bit form
    .replace(/(?:\u001b\[|\u009b)[0-?]*[ -/]*[@-~]?/gu, "") // CSI
    .replace(/(?:\u001b[P^_X]|[\u0090\u0098\u009e\u009f])[^\u001b\u009c]*(?:\u001b\\|\u009c)?/gu, "") // DCS, SOS, PM, APC
    .replace(/\u001b[ -/]*[0-~]?/gu, "") // any other escape sequence
    .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f]|\p{Cf}/gu, "")
    .replace(/<\/?[A-Za-z!][^<>]*>/gu, "") // markup tags
    .replace(/!?\[([^\]]*)\]\(([^()\s]*)\)/gu, "$1 ($2)") // Markdown links and images
    .replace(/[`*<>]+/gu, "")
    .replace(/(^|\s)#{1,6}(?=\s)/gu, "$1")
    .replace(/\s+/gu, " ")
    .trim();
}

/** Name parts (split at `-`, `_`, `.` and brackets, compared without case) that mark the value after `=` or `:` as a credential. */
const CREDENTIAL_PARTS = new Set([
  "auth", "authorization", "key", "apikey", "secret", "secretkey", "clientsecret", "token", "accesstoken", "refreshtoken",
  "password", "passwd", "pwd", "pass", "passphrase", "pw", "signature", "sig", "credential", "credentials", "session",
  "sessionid", "sid", "cookie", "privatekey",
]);

function credentialName(name: string): boolean {
  const lower = name.toLowerCase();
  if (keyParamName(name) || /secret|token|passw|apikey|api_key|api-key|credential/u.test(lower)) return true;
  const parts = lower.split(/[-_.[\]]+/u).filter(Boolean);
  return parts.some((part) => CREDENTIAL_PARTS.has(part)) || CREDENTIAL_PARTS.has(parts.join(""));
}

/** Header lines whose whole value is a credential, an auth scheme and its token included. */
const CREDENTIAL_HEADER = /\b((?:proxy-)?authorization|(?:set-)?cookie|x-api-key|x-secret-key)("?\s*[:=]\s*"?)(?:[A-Za-z-]+\s+)?[^\s",;)]+/giu;

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/gu, "\\$&");
}

/** `text` with each run of `%XX` escapes decoded where it is valid UTF-8. */
function percentDecoded(text: string): string {
  return text.replace(/(?:%[0-9A-Fa-f]{2})+/gu, (run) => { try { return decodeURIComponent(run); } catch { return run; } });
}

const NAMED_REFERENCES: Record<string, string> = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'" };

/** The character of a code point, or `fallback` when it is not one. */
function codePoint(value: number, fallback: string): string {
  return Number.isInteger(value) && value >= 0 && value <= 0x10ffff ? String.fromCodePoint(value) : fallback;
}

/**
 * `text` with its escapes decoded one level: `%XX` runs (UTF-8), literal JSON and JavaScript escapes (`\uXXXX`,
 * `\u{X}`, `\xXX`) and HTML character references (`&#N;`, `&#xH;`, `&amp;`, `&lt;`, `&gt;`, `&quot;`, `&apos;`).
 */
function escapesDecoded(text: string): string {
  return percentDecoded(text)
    .replace(/\\u\{([0-9A-Fa-f]{1,6})\}|\\u([0-9A-Fa-f]{4})|\\x([0-9A-Fa-f]{2})/gu, (all, braced?: string, four?: string, two?: string) =>
      codePoint(parseInt((braced ?? four ?? two)!, 16), all))
    .replace(/&#(?:([0-9]{1,7})|[xX]([0-9A-Fa-f]{1,6}));|&(amp|lt|gt|quot|apos);/gu, (all, decimal?: string, hex?: string, name?: string) =>
      name ? NAMED_REFERENCES[name]! : codePoint(decimal ? parseInt(decimal, 10) : parseInt(hex!, 16), all));
}

const BASE64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

/** The base64 spellings of `text` (UTF-8): standard with and without padding, and URL-safe without padding. */
function base64Spellings(text: string): string[] {
  const bytes = new TextEncoder().encode(text);
  let out = "";
  for (let at = 0; at < bytes.length; at += 3) {
    const [a, b, c] = [bytes[at]!, bytes[at + 1], bytes[at + 2]];
    const group = (a << 16) | ((b ?? 0) << 8) | (c ?? 0);
    out += BASE64[(group >> 18) & 63]! + BASE64[(group >> 12) & 63]!
      + (b === undefined ? "=" : BASE64[(group >> 6) & 63]!) + (c === undefined ? "=" : BASE64[group & 63]!);
  }
  const bare = out.replace(/=+$/u, "");
  return [...new Set([out, bare, bare.replace(/\+/gu, "-").replace(/\//gu, "_")])];
}

function processEnv(): Record<string, string | undefined> {
  return (globalThis as { process?: { env?: Record<string, string | undefined> } }).process?.env ?? {};
}

/** The known keys: `keys` and `FI_API_KEY` / `FI_SECRET_KEY` from the environment, long enough to look for. */
function knownKeys(keys: readonly (string | undefined)[]): string[] {
  const env = processEnv();
  return [...new Set([...keys, env.FI_API_KEY, env.FI_SECRET_KEY]
    .filter((key): key is string => typeof key === "string" && key.length >= MIN_KEY_LENGTH))];
}

interface KeyForms {
  /** One pattern for the spellings to mask whole, longest first: each key as an encoder writes it, and in base64 alone and as an `a:b` pair. */
  whole: RegExp;
  /** Each key's encoder spellings in lower case, for the part-of-a-key rule. */
  lower: string[];
  /** The spellings a request id is compared with: `lower` and the base64 spellings of each key and key pair, each in lower case, as they are and with every character that is not a letter or digit removed. */
  runs: string[];
}

/**
 * The forms of the last key list asked for, kept only while a masking scope is open: one error reads many strings with
 * the same keys. Cleared when the outermost scope ends, so no key list or sent header value is kept after use.
 */
let lastForms: { id: string; forms: KeyForms | null } | undefined;
/** How many masking scopes are open. */
let openScopes = 0;

/**
 * `run()` with the key forms it builds shared by every masking call inside it, and dropped when the outermost scope
 * ends (also when `run` throws). Each masking function opens one, so a single call keeps nothing either.
 */
export function maskingScope<T>(run: () => T): T {
  openScopes += 1;
  try {
    return run();
  } finally {
    openScopes -= 1;
    if (openScopes === 0) lastForms = undefined;
  }
}

/** Whether the masking state holds a key list or its forms; for tests, which check that nothing is kept after use. */
export function maskingStateHeld(): boolean {
  return lastForms !== undefined;
}

/** `text` with every character that is not an ASCII letter or digit removed. */
function alphanumeric(text: string): string {
  return text.replace(/[^A-Za-z0-9]/gu, "");
}

/** The masking forms of known `keys`; `null` without known keys. */
function keyForms(keys: readonly string[]): KeyForms | null {
  const id = keys.join("\u0000");
  if (lastForms?.id === id) return lastForms.forms;
  let forms: KeyForms | null = null;
  if (keys.length > 0) {
    const pairs = keys.flatMap((first) => keys.filter((second) => second !== first).map((second) => `${first}:${second}`));
    const all = [...new Set([...keys.flatMap(spellings), ...[...keys, ...pairs].flatMap(base64Spellings)])].sort((a, b) => b.length - a.length);
    const lower = keys.flatMap(spellings).map((key) => key.toLowerCase());
    const runs = [...lower, ...[...keys, ...pairs].flatMap(base64Spellings).map((form) => form.toLowerCase())];
    forms = {
      whole: new RegExp(all.map(escapeRegExp).join("|"), "giu"),
      lower,
      runs: [...new Set([...runs, ...runs.map(alphanumeric)])].filter((form) => form.length >= MIN_KEY_LENGTH),
    };
  }
  lastForms = { id, forms };
  return forms;
}

/**
 * `text` with the user's home directory (`HOME`, or `USERPROFILE`, compared without case) written as `~` where it
 * starts a path: at the start of the text, after a space, quote, bracket, `=`, `:` or `,`, or after `file://`.
 */
function homeAsTilde(text: string): string {
  const env = processEnv();
  const windows = !env.HOME && Boolean(env.USERPROFILE);
  const home = (env.HOME || env.USERPROFILE || "").replace(/[\\/]+$/u, "");
  if (home.length < 2) return text;
  return text.replace(new RegExp(`(?<=^|[\\s'"(\\[{<=:,]|file://)${escapeRegExp(home)}(?![A-Za-z0-9_.-])`, windows ? "giu" : "gu"), "~");
}

/**
 * `text` with each whole spelling of a known key (`keys`, and `FI_API_KEY` / `FI_SECRET_KEY` from the environment)
 * masked, in any letter case; nothing else is changed. For values where the part-of-a-key and
 * secret-shape rules of `maskSecrets` would mask ordinary text.
 */
export function maskKnownKeys(text: string, keys: readonly (string | undefined)[] = []): string {
  return maskingScope(() => {
    const forms = keyForms(knownKeys(keys));
    return forms ? text.replace(forms.whole, MASK) : text;
  });
}

/** How `maskSecrets` reads text. */
export interface MaskOptions {
  /**
   * `false` for identifier values (a server's `code` or `type`, a field name): only the known keys, their parts and the
   * home directory are masked, not the secret-shape rules, which would mask a long code that holds a digit.
   */
  shapes?: boolean;
}

/** The most rounds of decoding, masking and plain-text steps a server string is read through; text still changing after them is masked whole. */
const MAX_ROUNDS = 4;
/** The most characters of a server string read: the rest, from the last whole word on, is dropped before any other step. */
export const SERVER_READ = 4000;

/**
 * Server text as the SDK shows it: at most `SERVER_READ` characters read (a longer text ends in `...`), escapes decoded
 * (percent, JSON and HTML), then credentials masked (`maskSecrets`), then made plain (`plainText`), repeated until a
 * round changes nothing. Whatever order the server's escapes, format characters, markup
 * and key parts come in, the result holds no escape sequence, C0 or C1 control or format character, no markup, and
 * no spelling or part of a known key.
 */
export function maskedPlainText(text: string, keys: readonly (string | undefined)[] = [], options: MaskOptions = {}): string {
  return maskingScope(() => readServerText(text, (out) => maskSecrets(out, keys, options)));
}

/** `text` read to the `SERVER_READ` limit, then through `step` and `plainText` until a round changes nothing. */
function readServerText(text: string, step: (out: string) => string): string {
  if (text === "") return text;
  const cut = text.length > SERVER_READ;
  let out = cut ? text.slice(0, SERVER_READ).replace(/\S*$/u, "") : text;
  for (let round = 0; round < MAX_ROUNDS; round += 1) {
    const next = plainText(step(out));
    if (next === out) return cut ? `${next} ...`.trim() : next;
    out = next;
  }
  return MASK;
}

/** A request id that is only hex digits and dashes: eight to 128 hex digits. */
function hexShaped(text: string): boolean {
  return /^[0-9a-f-]+$/iu.test(text) && /^[0-9a-f]{8,128}$/iu.test(text.replace(/-/gu, ""));
}

/** The characters in a row of a known key that mask a request id. */
const REQUEST_ID_RUN = 4;
/** The characters in a row that mask a request id that is a UUID or another hex shape. */
const REQUEST_ID_HEX_RUN = 8;

/** The `size`-character pieces of the key spellings, and the spellings shorter than `size`, for `sharesRun`. */
function runPieces(forms: KeyForms, size: number): { pieces: Set<string>; short: string[] } {
  const pieces = new Set<string>();
  const short: string[] = [];
  for (const run of forms.runs) {
    if (run.length < size) short.push(run);
    for (let at = 0; at + size <= run.length; at += 1) pieces.add(run.slice(at, at + size));
  }
  return { pieces, short };
}

/**
 * Whether `text` holds `size` characters in a row (or a whole shorter key) of a known key in any spelling, compared
 * without case, with the separators kept and with every character that is not a letter or digit removed.
 */
function sharesRun(text: string, forms: KeyForms, size: number): boolean {
  const { pieces, short } = runPieces(forms, size);
  const lower = text.toLowerCase();
  return [lower, alphanumeric(lower)].some((read) => {
    if (short.some((run) => read.includes(run))) return true;
    for (let at = 0; at + size <= read.length; at += 1) {
      if (pieces.has(read.slice(at, at + size))) return true;
    }
    return false;
  });
}

/**
 * A request id as the SDK shows it. A UUID or other hex id (eight to 128 hex digits, dashes allowed) is kept as it is
 * unless, without its dashes, it shares eight characters in a row with a known key. Any other id is read as server
 * text (escapes decoded, then made plain) and is kept unless it shares four characters in a row with a known key
 * (`keys`, and `FI_API_KEY` / `FI_SECRET_KEY` from the environment; any spelling the masker knows, in any letter case,
 * compared with the separators kept and without them). An id that shares such a run is masked whole: `[masked]`, so a
 * key cut into short pieces by a separator or a format character shows none of its characters.
 */
export function maskedRequestId(text: string, keys: readonly (string | undefined)[] = []): string {
  return maskingScope(() => {
    const forms = keyForms(knownKeys(keys));
    if (hexShaped(text)) return forms && sharesRun(text.replace(/-/gu, ""), forms, REQUEST_ID_HEX_RUN) ? MASK : text;
    return readServerText(text, (out) => {
      const decoded = homeAsTilde(escapesDecoded(out));
      return forms && sharesRun(plainText(decoded), forms, REQUEST_ID_RUN) ? MASK : decoded;
    });
  });
}

/**
 * `text` with credentials masked: any spelling of a known key (`keys`, and `FI_API_KEY` / `FI_SECRET_KEY` from the
 * environment), in any letter case, base64 included (each key, and each pair as `a:b`), and any word holding a part of
 * one; URL user info (percent-encoded too); credential header lines; credential query and `name=value` /
 * `"name": "value"` items; Authorization-scheme tokens; JSON web tokens; and long mixed letter and digit tokens. The
 * user's home directory reads as `~`. Escapes (percent, JSON and HTML) are decoded one level first; for server text
 * use `maskedPlainText`, which decodes until nothing changes and makes the text plain. With `shapes: false` only the
 * known keys, their parts and the home directory are masked.
 */
export function maskSecrets(text: string, keys: readonly (string | undefined)[] = [], options: MaskOptions = {}): string {
  return maskingScope(() => maskedWith(text, keyForms(knownKeys(keys)), options));
}

/** `maskSecrets` with the key forms already built. */
function maskedWith(text: string, forms: KeyForms | null, options: MaskOptions): string {
  let out = homeAsTilde(escapesDecoded(text));
  if (forms) out = out.replace(forms.whole, MASK);
  if (options.shapes !== false) out = maskShapes(out);
  if (!forms) return out;
  return out.replace(/[A-Za-z0-9_.~+/=%-]{3,}/gu, (word) => (word.includes(MASK) || holdsKeyPart(word.toLowerCase(), forms.lower) ? MASK : word));
}

/** `text` with secret-shaped parts masked: URL user info, credential header lines, scheme tokens, credential items, JSON web tokens and long mixed letter and digit tokens. */
function maskShapes(text: string): string {
  return text
    .replace(/(^|[^A-Za-z0-9+.-])((?:[A-Za-z][A-Za-z0-9+.-]*:)?\/\/)[^\s/?#@]*@/gu, `$1$2${MASK}@`)
    .replace(CREDENTIAL_HEADER, `$1$2${MASK}`)
    .replace(/\b(Bearer|Basic|Token|Digest|Context|ApiKey)\s+(?=[A-Za-z._~+/=-]*[0-9+/=_-])[A-Za-z0-9._~+/=-]{6,}/gu, `$1 ${MASK}`)
    .replace(/("?)([A-Za-z0-9_.%[\]-]+)\1(\s*[=:]\s*)(?!\/\/)("?)[^\s"&;,)]+/gu, (all, quote: string, name: string, sep: string, valueQuote: string) =>
      credentialName(name) && !all.endsWith(MASK) ? `${quote}${name}${quote}${sep}${valueQuote}${MASK}` : all)
    .replace(/\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*/gu, MASK)
    .replace(/[A-Za-z0-9_+=-]{20,}/gu, (word) =>
      /\d/u.test(word) && /[A-Za-z]/u.test(word) && !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/iu.test(word) ? MASK : word);
}

/**
 * Whether `word` holds `KEY_FRAGMENT` characters in a row of a known key, is itself a part of one at least that long,
 * or is a shorter start or end of one (`KEY_EDGE` characters or more). Both sides are lower case.
 */
function holdsKeyPart(word: string, known: readonly string[]): boolean {
  for (const key of known) {
    if (word.length < KEY_FRAGMENT) {
      if (word.length >= KEY_EDGE && (key.startsWith(word) || key.endsWith(word))) return true;
      continue;
    }
    if (key.includes(word)) return true;
    for (let at = 0; at + KEY_FRAGMENT <= word.length; at += 1) {
      if (key.includes(word.slice(at, at + KEY_FRAGMENT))) return true;
    }
  }
  return false;
}
