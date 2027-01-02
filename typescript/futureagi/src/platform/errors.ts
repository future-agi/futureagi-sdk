// One error hierarchy for every resource.

/** Base class for every error the platform client throws. */
export class FutureAGIError extends Error {
  constructor(message: string) {
    super(message);
    this.name = new.target.name;
  }
}

/**
 * The request never got a response (DNS, TLS, timeout, connection reset). It is also the base for refused redirects
 * (RedirectNotFollowedError, and the refusal of a redirect to another origin), where an answer arrived but was not
 * used.
 *
 * When the request failed below HTTP, `cause` holds the name, message and code of what the runtime (or the caller's
 * `fetch`) reported, and the same of its own `cause`.
 */
export class APIConnectionError extends FutureAGIError {
  constructor(message: string, cause?: unknown) {
    super(message);
    // Not enumerable, as the `cause` of any error: JSON and copies leave it out. Not declared as a field, so that its
    // type stays that of `Error`.
    if (cause !== undefined) Object.defineProperty(this, "cause", { value: cause, configurable: true, writable: true });
  }
}

interface ConnectionErrorCause {
  readonly name: string;
  readonly message: string;
  readonly code?: string;
  readonly cause?: ConnectionErrorCause;
}

/**
 * The server answered with a redirect that the runtime does not expose: a browser fetch made with redirect "manual"
 * gets a filtered "opaqueredirect" response with no readable status, headers or body, so the redirect cannot be
 * followed or read. The server answered; no numeric status is reported because the runtime withheld it.
 */
export class RedirectNotFollowedError extends APIConnectionError {}

/**
 * The API answered with an error status. `type`, `code` and `detail` come from the backend's
 * error envelope (`{status: false, type, code, detail, ...}`) when it is present. A simulation
 * environment refusal (`{error, message, retryable}`) gives its `error` as `code`.
 */
export class APIError extends FutureAGIError {
  readonly status: number;
  readonly body: unknown;
  readonly type: string | null;
  readonly code: string | null;
  readonly detail: unknown;
  readonly requestId: string | null;

  constructor(message: string, status: number, body: unknown, requestId: string | null = null) {
    super(message);
    this.status = status;
    this.body = body;
    const envelope = isRecord(body) ? body : {};
    this.type = typeof envelope.type === "string" ? envelope.type : null;
    this.code =
      typeof envelope.code === "string" ? envelope.code : typeof envelope.error === "string" ? envelope.error : null;
    this.detail = envelope.detail;
    this.requestId = requestId;
  }
}

/** A successful response did not satisfy its checked public schema. Never includes body values. */
export class ResponseValidationError extends FutureAGIError {}

export class BadRequestError extends APIError {}
export class AuthenticationError extends APIError {}
/** Feature not on the organization's plan. */
export class PaymentRequiredError extends APIError {}
export class PermissionDeniedError extends APIError {}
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

/** Only these fields of an error and its causes: the whole object can hold the request with its keys (an axios error) or
 * a certificate that refers to itself (a TLS error). */
function describeCause(error: unknown, depth = 3): ConnectionErrorCause {
  if (!isRecord(error)) return { name: "Error", message: String(error) };
  return {
    name: String(error.name ?? "Error"),
    message: String(error.message ?? ""),
    ...(typeof error.code === "string" ? { code: error.code } : {}),
    ...(isRecord(error.cause) && depth > 1 ? { cause: describeCause(error.cause, depth - 1) } : {}),
  };
}

/** The error for a request that got no response. fetch itself says only "fetch failed"; the reason (DNS, TLS, refused
 * connection) is in the `cause` it sets, whose message can be empty while its code is not. */
export function connectionError(error: unknown): APIConnectionError {
  const message = error instanceof Error ? error.message : String(error);
  const cause = describeCause(error);
  const reason = cause.cause?.code === undefined ? "" : (cause.cause.message || cause.cause.code).trim();
  return new APIConnectionError(message.includes(reason) ? message : `${message}: ${reason}`, cause);
}

/** Build the typed error for a non-2xx response whose body has already been read. */
export function errorFromResponse(status: number, text: string, requestId: string | null): APIError {
  let body: unknown = text;
  try {
    body = JSON.parse(text);
  } catch {
    // not JSON: keep the text
  }
  let message: string | null = null;
  if (isRecord(body)) {
    const candidate = body.message || body.error || body.detail;
    if (candidate) {
      message = typeof candidate === "string" ? candidate : JSON.stringify(candidate); // DRF field errors: {"field": ["..."]}
    }
  }
  const cls = BY_STATUS[status] ?? (status >= 500 ? InternalServerError : APIError);
  return new cls(`${status} ${message ?? `HTTP ${status}`}`, status, body, requestId);
}
