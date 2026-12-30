// The answer to a sandbox command: server-sent events (`started`, `stdout`, `stderr`, `exit`) or one JSON record.

import { isRecord } from "../platform/errors";
import type { RequestOptions } from "../platform";

/**
 * How a sandbox command ended. It succeeded only when `exitCode === 0`.
 *
 * A command that was killed, for example because memory ran out, has either `exitCode` 137 or no exit code (null) with
 * `signal` set, such as `SIGKILL`. `exitCode === 0` is false in both cases. `exitCode` is null too when the command
 * never started or its end could not be read; `error` then says why. `timedOut` and `cancelled` say that the service
 * stopped it, `truncated` that output over the limit was dropped. `raw` is the closing record as the service sent it.
 */
export interface ExecResult {
  readonly stdout: string;
  readonly stderr: string;
  readonly exitCode: number | null;
  readonly raw: Record<string, unknown>;
  readonly signal?: string;
  readonly timedOut?: boolean;
  readonly cancelled?: boolean;
  readonly truncated?: boolean;
  readonly durationMs?: number;
  readonly error?: string;
  readonly execId?: string;
}

/** `failure` is the service's message when it failed after the command started; `started` tells a cut answer from one
 * that is not about a command at all. */
export interface ExecAnswer {
  readonly result: ExecResult;
  readonly started: boolean;
  readonly ended: boolean;
  readonly failure?: string;
}

const COMMAND_EVENTS = new Set(["started", "stdout", "stderr", "exit", "error"]);

export function readExecAnswer(payload: unknown): ExecAnswer {
  if (isRecord(payload)) {
    const ended = ["exit_code", "exitCode", "code"].some((name) => name in payload);
    return { result: closingRecord(payload, payload.stdout, payload.stderr, payload.execId), started: true, ended };
  }
  const output = { stdout: "", stderr: "" };
  let execId: unknown;
  let closing: Record<string, unknown> | undefined;
  let failure: string | undefined;
  let started = false;
  for (const [event, data] of events(typeof payload === "string" ? payload : "")) {
    started ||= COMMAND_EVENTS.has(event);
    if (event === "stdout" || event === "stderr") output[event] += String(data.data ?? "");
    else if (event === "started") execId = data.execId;
    else if (event === "exit") closing = data;
    else if (event === "error") failure = String(data.message ?? "no reason given");
  }
  const result = closingRecord(closing ?? {}, output.stdout, output.stderr, execId);
  return { result, started, ended: closing !== undefined, ...(failure === undefined ? {} : { failure }) };
}

const SERVICE_DEFAULT_SECONDS = 60;
// The service stops a command at its time limit and then reports it, so its answer can come after that limit.
const ANSWER_MARGIN_SECONDS = 30;

/** `options` with room for the command. A time limit in `options`, and a longer one of the client, stay as they are;
 * so does a shorter one of the client when the command has no limit of its own. All limits are of the whole request. */
export function execOptions(
  clientTimeout: number | undefined,
  options: RequestOptions | undefined,
  timeoutSeconds: number | undefined,
): RequestOptions | undefined {
  if (options?.timeout !== undefined || !clientTimeout) return options;
  if (timeoutSeconds === undefined && clientTimeout < SERVICE_DEFAULT_SECONDS * 1000) return options;
  const needed = ((timeoutSeconds ?? SERVICE_DEFAULT_SECONDS) + ANSWER_MARGIN_SECONDS) * 1000;
  return clientTimeout >= needed ? options : { ...options, timeout: needed };
}

function closingRecord(record: Record<string, unknown>, stdout: unknown, stderr: unknown, execId: unknown): ExecResult {
  const code = record.exit_code ?? record.exitCode ?? record.code;
  const exitCode = code === undefined || code === null || !Number.isFinite(Number(code)) ? null : Number(code);
  return {
    stdout: String(stdout ?? ""),
    stderr: String(stderr ?? ""),
    exitCode,
    raw: { ...record },
    timedOut: Boolean(record.timedOut),
    cancelled: Boolean(record.cancelled),
    truncated: Boolean(record.truncated),
    ...(typeof record.signal === "string" ? { signal: record.signal } : {}),
    ...(typeof record.durationMs === "number" ? { durationMs: record.durationMs } : {}),
    ...(typeof record.error === "string" ? { error: record.error } : {}),
    ...(typeof execId === "string" ? { execId } : {}),
  };
}

/** Name and data of each complete event. */
function* events(text: string): Generator<[string, Record<string, unknown>]> {
  let name = "";
  let data: string[] = [];
  const lines = text.split(/\r\n|\r|\n/);
  lines.pop(); // what follows the last line end is not a line
  for (const line of lines) {
    const colon = line.indexOf(":");
    const field = colon < 0 ? line : line.slice(0, colon);
    const value = colon < 0 ? "" : line.slice(colon + 1).replace(/^ /, "");
    if (field === "event") {
      name = value;
    } else if (field === "data") {
      data.push(value);
    } else if (line === "") {
      let record: unknown;
      try {
        record = JSON.parse(data.join("\n"));
      } catch {
        record = undefined; // an event without data, or not one of the service
      }
      if (isRecord(record)) yield [name, record];
      name = "";
      data = [];
    }
  }
}
