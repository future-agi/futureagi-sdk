/**
 * The shape a refused call shares: a stable `code`, a one-sentence `cause` (what was refused and why, by name, without
 * values) and a one-sentence `next` (the action that gets past it). The error message is `cause + " Next: " + next`.
 * Both sentences are plain text. The SDK's own words are the same for every call; only the server's words quoted in
 * `cause` come from the response, and they go through `maskedPlainText` before they are stored.
 */

/** The refusal fields an error carries; read-only on the error. */
export interface Refusal {
  /** The refusal family: `auth` for missing or rejected keys. */
  readonly kind: "auth";
  /** Stable machine code, such as `SDK_AUTH_KEYS_MISSING`. */
  readonly code: string;
  /** What was refused and why, in one sentence. */
  readonly cause: string;
  /** The action that gets past the refusal, in one sentence. */
  readonly next: string;
  /** Whether the same call can succeed without a change. */
  readonly retryable: boolean;
}

/** The platform `Client` was built without both keys. */
export const SDK_AUTH_KEYS_MISSING = "SDK_AUTH_KEYS_MISSING";
/** The server answered 401 or 403 to a call signed with the API key pair. */
export const SDK_AUTH_KEYS_REJECTED = "SDK_AUTH_KEYS_REJECTED";

/** The error message of a refusal. */
export function refusalMessage(refusal: Refusal): string {
  return `${refusal.cause} Next: ${refusal.next}`;
}

/** Store the refusal fields on `target` as read-only, enumerable properties. */
export function defineRefusal(target: object, refusal: Refusal): void {
  const field = (value: unknown): PropertyDescriptor => ({ value, enumerable: true, writable: false, configurable: false });
  Object.defineProperties(target, {
    kind: field(refusal.kind),
    code: field(refusal.code),
    cause: field(refusal.cause),
    next: field(refusal.next),
    retryable: field(refusal.retryable),
  });
}
