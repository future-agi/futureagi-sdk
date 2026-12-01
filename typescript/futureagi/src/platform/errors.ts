// One error hierarchy for every resource.

import { rejectedKeysRefusal } from "../_core/auth-refusals";
import { maskedPlainText, maskedRequestId, maskingScope, SERVER_READ } from "../_core/mask";
import { defineRefusal, Refusal, refusalMessage } from "../_core/refusal";

/** Base class for every error the platform client throws. */
export class FutureAGIError extends Error {
  constructor(message: string) {
    super(message);
    this.name = new.target.name;
  }
}

/** The request got no response (DNS, TLS, timeout, connection reset). */
export class APIConnectionError extends FutureAGIError {}

/**
 * The API answered with an error status. `type`, `code` and `detail` come from the backend's
 * error envelope (`{status: false, type, code, detail, ...}`) when it is present. A simulation
 * environment refusal (`{error, message, retryable}`) gives its `error` as `code`. With a `refusal`
 * (a 401 or 403 to a call signed with the API key pair), the message is `cause + " Next: " + next`,
 * `kind`, `code`, `cause`, `next` and `retryable` are the refusal's, and the envelope's code stays in `serverCode`.
 *
 * Each server string copied onto the error is masked and made plain by `maskedPlainText` with `keys` (the call's
 * credentials) and `FI_API_KEY` / `FI_SECRET_KEY` from the environment: every string in `detail` and the server's
 * words in the message in full; `type`, `code`, `serverCode`, `requestId` and the names in `detail` as identifiers
 * (known keys and their parts only, so a long code that holds a digit stays readable). `requestId` is read by
 * `maskedRequestId`: a UUID or other hex id stays as it is unless it shares eight characters in a row with a key;
 * any other id is masked whole (`[masked]`) when it shares four characters in a row with a key, and an ordinary id
 * that shares none stays readable.
 * `body` is the server's own data as it was received, not masked: it is not enumerable, so `JSON.stringify(error)`
 * and `util.inspect(error)` leave it out. Read it only where a credential the server repeats may be shown.
 */
export class APIError extends FutureAGIError {
  readonly status: number;
  /** The server's response body as it was received (JSON, or the text when it is not JSON). Not masked; not enumerable. */
  declare readonly body: unknown;
  readonly type: string | null;
  readonly code: string | null;
  /** The backend envelope's own `code` (or simulation `error`); the same as `code` unless the error is a refusal. */
  readonly serverCode: string | null;
  readonly detail: unknown;
  readonly requestId: string | null;

  constructor(
    message: string, status: number, body: unknown, requestId: string | null = null, refusal?: Refusal,
    keys: readonly (string | undefined)[] = [],
  ) {
    super(refusal ? refusalMessage(refusal) : message);
    this.status = status;
    Object.defineProperty(this, "body", { value: body, enumerable: false, writable: false, configurable: true });
    const envelope = isRecord(body) ? body : {};
    const masked = (value: unknown): string | null => (typeof value === "string" ? maskedPlainText(value, keys, { shapes: false }) : null);
    // one masking scope for every field: the key forms are built once and dropped when the error is built
    const fields = maskingScope(() => ({
      type: masked(envelope.type),
      code: masked(envelope.code) ?? masked(envelope.error),
      detail: maskedDetail(envelope.detail, keys),
      requestId: requestId === null ? null : maskedRequestId(requestId, keys),
    }));
    this.type = fields.type;
    this.code = fields.code;
    this.serverCode = this.code;
    this.detail = fields.detail;
    this.requestId = fields.requestId;
    if (refusal) defineRefusal(this, refusal);
  }
}

/** How deep a structured `detail` is followed; anything deeper is masked whole. */
const MAX_DETAIL_DEPTH = 8;
/** The most characters of a structured `detail`'s strings read in all; the entries after them are left out. */
const DETAIL_READ = 4 * SERVER_READ;
/** What each string or name read costs at least, so many short strings reach `DETAIL_READ` too. */
const DETAIL_ITEM_COST = 16;
/** The most values of a structured `detail` followed; the entries after them are left out. */
const MAX_DETAIL_ITEMS = 2000;

/**
 * `detail` with its shape kept: each string read through `maskedPlainText`, each name as an identifier (a name that
 * masks to one already used gets a number after it, so no entry is lost). Past `DETAIL_READ` characters or
 * `MAX_DETAIL_ITEMS` values the rest is left out; `body` holds all of it.
 */
export function maskedDetail(value: unknown, keys: readonly (string | undefined)[]): unknown {
  let left = DETAIL_READ;
  let items = MAX_DETAIL_ITEMS;
  const text = (item: string, identifier: boolean): string => {
    if (left <= 0) return "[masked]";
    left -= Math.max(DETAIL_ITEM_COST, Math.min(item.length, SERVER_READ));
    return maskedPlainText(item, keys, { shapes: !identifier });
  };
  const walk = (item: unknown, depth: number): unknown => {
    if (typeof item === "string") return text(item, false);
    if (item === null || typeof item !== "object") return item;
    if (depth >= MAX_DETAIL_DEPTH) return "[masked]";
    const list = Array.isArray(item);
    const out: unknown[] = [];
    const record: Record<string, unknown> = {};
    for (const [name, entry] of list ? item.map((entry, at) => [String(at), entry] as const) : Object.entries(item)) {
      if (items <= 0 || left <= 0) break;
      items -= 1;
      if (list) {
        out.push(walk(entry, depth + 1));
        continue;
      }
      const masked = text(name, true);
      let shown = masked;
      for (let count = 2; Object.prototype.hasOwnProperty.call(record, shown); count += 1) shown = `${masked} ${count}`;
      // defined, not assigned, so a name such as `__proto__` stays a field
      Object.defineProperty(record, shown, { value: walk(entry, depth + 1), enumerable: true, writable: true, configurable: true });
    }
    return list ? out : record;
  };
  return walk(value, 0);
}

/**
 * `error` again as a `cls` with an SDK `message`: the same status, body and request id, and the server fields as
 * `error` holds them, already masked with the call's keys.
 */
export function rewrapError<T extends APIError>(
  cls: new (message: string, status: number, body: unknown, requestId?: string | null) => T, message: string, error: APIError,
): T {
  const out = new cls(message, error.status, error.body, error.requestId);
  for (const name of ["type", "code", "serverCode", "detail", "requestId"] as const) {
    Object.defineProperty(out, name, { value: error[name], enumerable: true, writable: true, configurable: true });
  }
  return out;
}

/** A successful response did not satisfy its checked public schema. Never includes body values. */
export class ResponseValidationError extends FutureAGIError {}

export class BadRequestError extends APIError {}

/**
 * 401. On a call signed with the API key pair it is a refusal: `kind` is `auth`, `code` is `SDK_AUTH_KEYS_REJECTED`,
 * `cause` holds the server's message (plain text, credentials masked), `next` names the settings to check and
 * `retryable` is `false`. On a context-credential call those fields are absent and `code` is the server's.
 */
export class AuthenticationError extends APIError {
  declare readonly kind?: "auth";
  declare readonly cause?: string;
  declare readonly next?: string;
  declare readonly retryable?: boolean;
}
/** Feature not on the organization's plan. */
export class PaymentRequiredError extends APIError {}

/** 403. The same refusal fields as `AuthenticationError` on a call signed with the API key pair; none on `WrongRegionError`. */
export class PermissionDeniedError extends APIError {
  declare readonly kind?: "auth";
  declare readonly cause?: string;
  declare readonly next?: string;
  declare readonly retryable?: boolean;
}

/** The exact 403 `error: "wrong_region"` response; correction is manual, not automatic. */
export class WrongRegionError extends PermissionDeniedError {
  readonly code = "wrong_region";

  constructor() {
    super(
      "403 The selected regional base rejected this request (wrong_region). " +
        "Manually select the intended regional base: US https://api.futureagi.com or " +
        "EU https://api-eu.futureagi.com using baseUrl / FI_BASE_URL. " +
        "The SDK does not discover residency and does not probe, redirect or retry against another region.",
      403, { error: "wrong_region" },
    );
  }
}

/** Only the frozen top-level string envelope at 403 is regional evidence. Do not infer it from a
 * nested code, wrapper, status alone or response prose; check before any privacy transformation. */
function isWrongRegionResponse(status: number, body: unknown): boolean {
  return status === 403 && body !== null && typeof body === "object" && !Array.isArray(body) &&
    Object.prototype.hasOwnProperty.call(body, "error") && (body as Record<string, unknown>).error === "wrong_region";
}

export class NotFoundError extends APIError {}
export class ConflictError extends APIError {}
export class UnprocessableEntityError extends APIError {}
export class RateLimitError extends APIError {}
export class InternalServerError extends APIError {}

const BY_STATUS: Record<number, typeof APIError> = {
  400: BadRequestError,
  401: AuthenticationError,
  402: PaymentRequiredError,
  403: PermissionDeniedError,
  404: NotFoundError,
  409: ConflictError,
  422: UnprocessableEntityError,
  429: RateLimitError,
};

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Build the typed error for a non-2xx response whose body has already been read. `keyAuth` is false for a
 * call signed with a context credential: the key refusal does not apply to it. `keys` are the call's credential
 * values (the configured ones and the ones its headers carried), masked wherever a server string on the error
 * repeats any part of them. */
export function errorFromResponse(
  status: number, text: string, requestId: string | null, keyAuth = true, keys: readonly (string | undefined)[] = [],
): APIError {
  return maskingScope(() => builtError(status, text, requestId, keyAuth, keys));
}

function builtError(
  status: number, text: string, requestId: string | null, keyAuth: boolean, keys: readonly (string | undefined)[],
): APIError {
  let body: unknown = text;
  try {
    body = JSON.parse(text);
  } catch {
    // not JSON: keep the text
  }
  if (isWrongRegionResponse(status, body)) {
    return new WrongRegionError();
  }
  let message: string | null = null;
  const candidate = isRecord(body) ? body.message ?? body.error ?? body.detail : undefined;
  if (candidate !== undefined && candidate !== null) {
    // DRF field errors ({"field": ["..."]}) as JSON of the masked structure, so the masking keeps the JSON whole
    message = typeof candidate === "string" ? maskedPlainText(candidate, keys) : JSON.stringify(maskedDetail(candidate, keys)) ?? "";
  }
  const cls = BY_STATUS[status] ?? (status >= 500 ? InternalServerError : APIError);
  if (keyAuth && (status === 401 || status === 403)) {
    const refusal = rejectedKeysRefusal(status, candidate, keys);
    return new cls(refusalMessage(refusal), status, body, requestId, refusal, keys);
  }
  return new cls(`${status} ${message || `HTTP ${status}`}`, status, body, requestId, undefined, keys);
}
