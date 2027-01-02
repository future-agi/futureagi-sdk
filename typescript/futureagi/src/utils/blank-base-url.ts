const TEXT = "FI_BASE_URL is empty. Set it to the address of your server, or remove the variable to use https://api.futureagi.com.";

/**
 * Throws when `baseUrl` is an FI_BASE_URL of only spaces. A client is created with it and works until it needs the
 * server: its request then fails with the TypeError of `new URL`, in a text that names the variable.
 */
export function refuseBlankBaseUrl(baseUrl: string): void {
  if (baseUrl !== "" && !baseUrl.trim() && baseUrl === globalThis.process?.env.FI_BASE_URL) {
    throw Object.assign(new TypeError(TEXT), { code: "ERR_INVALID_URL" });
  }
}

/** Whether `error` comes from `refuseBlankBaseUrl`, for a client that puts request errors into an SDKException. */
export function isBlankBaseUrlError(error: unknown): error is TypeError {
  return error instanceof TypeError && error.message === TEXT;
}
