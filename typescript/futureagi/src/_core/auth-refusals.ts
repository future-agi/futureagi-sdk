/** The refusals of a platform call made without keys or answered 401 / 403 with keys: the shared shape of `./refusal`. */

import { maskedPlainText } from "./mask";
import { Refusal, SDK_AUTH_KEYS_MISSING, SDK_AUTH_KEYS_REJECTED } from "./refusal";

const KEYS_MISSING_NEXT = "Set FI_API_KEY and FI_SECRET_KEY, or pass apiKey and secretKey to the platform Client.";
/** One step for every 401 or 403 on a keyed call, whatever the server says: the answer reveals nothing about the keys. */
const KEYS_REJECTED_NEXT = "Check FI_API_KEY and FI_SECRET_KEY, or the apiKey and secretKey options of the platform Client.";

/** The most words of a server message kept in a `cause`, so the sentence stays within 40 words. */
const SERVER_WORDS = 25;
/** The most characters of a server message kept in a `cause`. */
const SERVER_CHARS = 240;
/** The most characters of a server message read at all: the rest is dropped before any other step. */
const SERVER_READ = 4000;

/** The refusal of a platform `Client` built without both keys. Reads only whether each key is set. */
export function missingKeysRefusal(apiKey: string | undefined, secretKey: string | undefined): Refusal {
  const missing = [...(apiKey ? [] : ["FI_API_KEY (apiKey)"]), ...(secretKey ? [] : ["FI_SECRET_KEY (secretKey)"])];
  const cause = `The platform Client was not created because ${missing.join(" and ")} ${missing.length > 1 ? "are" : "is"} not set.`;
  return Object.freeze({ kind: "auth", code: SDK_AUTH_KEYS_MISSING, cause, next: KEYS_MISSING_NEXT, retryable: false });
}

/**
 * The refusal of a 401 or 403 to a call signed with the API key pair. The server's message stays in `cause`, decoded,
 * masked and made plain by `maskedPlainText`: no terminal control sequence, format character or markup, and no
 * secret-shaped text or part of `keys`. Only the server's part is masked: the SDK's own words, `code` and `next` are the same for every
 * keyed 401 and 403.
 */
export function rejectedKeysRefusal(status: number, serverMessage: unknown, keys: readonly (string | undefined)[]): Refusal {
  const said = serverMessage === null || serverMessage === undefined ? "" : serverText(flatten(serverMessage, 0), keys);
  const cause = `The server refused this call for the API key pair (${status}${said ? `: ${said}` : ""}).`;
  return Object.freeze({ kind: "auth", code: SDK_AUTH_KEYS_REJECTED, cause, next: KEYS_REJECTED_NEXT, retryable: false });
}

/** A structured server message (DRF field errors: `{"field": ["..."]}`) as text: `field: first; second`. */
function flatten(value: unknown, depth: number): string {
  if (typeof value === "string") return value;
  if (depth > 3 || value === null || typeof value !== "object") return typeof value === "object" ? "" : String(value);
  const parts: string[] = [];
  let size = 0;
  for (const [name, item] of Object.entries(value as Record<string, unknown>)) {
    if (size > SERVER_READ) break;
    const text = flatten(item, depth + 1);
    const part = Array.isArray(value) ? text : `${name}: ${text}`;
    if (!part) continue;
    parts.push(part);
    size += part.length;
  }
  return parts.join("; ");
}

/**
 * A server message as part of one sentence of plain text: at most `SERVER_READ` characters read, decoded, masked and
 * made plain, inner sentence breaks joined with semicolons, at most `SERVER_WORDS` words and `SERVER_CHARS` characters.
 */
function serverText(message: string, keys: readonly (string | undefined)[]): string {
  const read = message.length > SERVER_READ ? message.slice(0, SERVER_READ).replace(/\S*$/u, "") : message;
  let text = trimEnd(maskedPlainText(read, keys)).replace(/[.!?]+ (?=\S)/gu, "; ");
  const words = text.split(" ").filter(Boolean);
  if (words.length > SERVER_WORDS) text = `${words.slice(0, SERVER_WORDS).join(" ")}...`;
  if (text.length > SERVER_CHARS) text = `${text.slice(0, SERVER_CHARS).replace(/ \S*$/u, "")}...`;
  return text;
}

/** `text` without its closing punctuation and spaces. */
function trimEnd(text: string): string {
  let end = text.length;
  while (end > 0 && ".!?;:, ".includes(text[end - 1]!)) end -= 1;
  return text.slice(0, end);
}
