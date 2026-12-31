import { CommandFailedError, CommandIncompleteError, FutureAGIClient, SandboxError } from "../index";
import type { FutureAGIClientConfig, SandboxExecOptions } from "../sandbox";
import { execOptions } from "../sandbox/exec";

const URL = "http://127.0.0.1:4100/omega/api";
const KEYS = { apiKey: "synthetic-key", secretKey: "synthetic-secret" };
const TOKEN = { platformToken: "synthetic-token" };
const ENDED = { exitCode: 0, timedOut: false, cancelled: false, truncated: false, durationMs: 7 };
const STARTED = event("started", { execId: "exec-1", sandboxId: "sb-1" });

function event(name: string, data: Record<string, unknown>): string {
  return `id: 1\nevent: ${name}\ndata: ${JSON.stringify(data)}\n\n`;
}

function stream(...events: string[]): Response {
  return new Response(events.join(""), { headers: { "content-type": "text/event-stream; charset=utf-8" } });
}

const sent: Record<string, unknown>[] = [];

async function run(
  credentials: Partial<FutureAGIClientConfig>,
  answer: Response,
  options?: SandboxExecOptions,
) {
  const client = new FutureAGIClient({
    ...credentials,
    platformBaseUrl: URL,
    fetch: async (input, init) => {
      if (!String(input).endsWith("/exec")) return Response.json({ sandbox: { id: "sb-1" } });
      sent.push(JSON.parse(String(init?.body)));
      return answer;
    },
  });
  const sandbox = await client.sandboxes.connect("sb-1");
  return sandbox.commands.run("make", options);
}

describe.each([
  ["API keys", KEYS],
  ["a token", TOKEN],
])("commands in a sandbox with %s", (_, credentials) => {
  test("the output and the exit code", async () => {
    const answer = stream(
      STARTED,
      event("stdout", { data: "a\u2028b" }),
      ": keep-alive\n\n",
      event("stderr", { data: "warn\n" }),
      event("stdout", { data: "\n{}\n\n" }),
      event("later", { data: "unknown" }),
      event("exit", { ...ENDED, exitCode: 3 }),
    );
    const result = await run(credentials, answer, { cwd: "app", env: { A: "b" }, timeoutSeconds: 5 });
    expect(result).toEqual({
      stdout: "a\u2028b\n{}\n\n",
      stderr: "warn\n",
      exitCode: 3,
      raw: { ...ENDED, exitCode: 3 },
      timedOut: false,
      cancelled: false,
      truncated: false,
      durationMs: 7,
      execId: "exec-1",
    });
    expect(sent.pop()).toEqual({ command: "make", cwd: "app", env: { A: "b" }, timeoutSeconds: 5 });
  });

  test("a command that the service stopped, and one that never started", async () => {
    const stopped = { ...ENDED, exitCode: null, signal: "SIGTERM", timedOut: true };
    expect(await run(credentials, stream(STARTED, event("exit", stopped)))).toMatchObject({
      exitCode: null,
      signal: "SIGTERM",
      timedOut: true,
    });
    const refused = { ...ENDED, exitCode: null, error: "could not start" };
    expect(await run(credentials, stream(event("exit", refused)))).toMatchObject({ exitCode: null, error: "could not start" });
  });

  test("an answer that ends before the exit status", async () => {
    const cut = event("exit", ENDED).slice(0, -1);
    const failure = await run(credentials, stream(STARTED, event("stdout", { data: "half" }), cut)).catch((error) => error);
    expect(failure).toBeInstanceOf(CommandIncompleteError);
    expect(failure).toMatchObject({ execId: "exec-1", stdout: "half", stderr: "" });
    expect(failure.message).toContain("sandbox sb-1");
  });

  test("a service that fails while the command runs", async () => {
    const answer = stream(STARTED, event("stdout", { data: "half" }), event("error", { message: "disk lost" }));
    const failure = await run(credentials, answer).catch((error) => error);
    expect(failure).toBeInstanceOf(CommandFailedError);
    expect(failure).toMatchObject({ message: expect.stringContaining("disk lost"), stdout: "half" });
  });

  test("an answer of another service is not a success", async () => {
    const page = new Response("<html>Sign in</html>", { headers: { "content-type": "text/html" } });
    await expect(run(credentials, page)).rejects.toThrow("Check the base URL");
    await expect(run(credentials, new Response(null, { status: 204 }))).rejects.toBeInstanceOf(SandboxError);
  });

  test("a JSON answer", async () => {
    expect(await run(credentials, Response.json({ stdout: "hi\n", stderr: "", exit_code: 2 }))).toMatchObject({
      stdout: "hi\n",
      exitCode: 2,
    });
    await expect(run(credentials, Response.json({ stdout: "hi\n" }))).rejects.toBeInstanceOf(CommandIncompleteError);
  });
});

test.each(["\r\n", "\r"])("an event stream with other line ends", async (newline) => {
  const answer = stream((event("stdout", { data: "hi" }) + event("exit", ENDED)).split("\n").join(newline));
  expect(await run(KEYS, answer)).toMatchObject({ stdout: "hi", exitCode: 0 });
});

test.each([
  [60_000, undefined, 900, 930_000],
  [60_000, undefined, undefined, 90_000],
  [5_000, undefined, undefined, undefined],
  [5_000, undefined, 20, 50_000],
  [2_000_000, undefined, 900, undefined],
  [undefined, undefined, 900, undefined],
  [60_000, 3_000, 900, 3_000],
])("client limit %p, call limit %p, command limit %p: the request waits %p ms", (client, call, command, expected) => {
  const options = call === undefined ? { maxRetries: 0 } : { maxRetries: 0, timeout: call };
  expect(execOptions(client, options, command)).toEqual(expected === undefined ? options : { maxRetries: 0, timeout: expected });
});

test.each([
  ["API keys", KEYS],
  ["a token", TOKEN],
])("a command may run longer than the time limit of a client with %s", async (_, credentials) => {
  const client = new FutureAGIClient({
    ...credentials,
    platformBaseUrl: URL,
    timeout: 50,
    fetch: (input, init) =>
      new Promise((resolve, reject) => {
        if (!String(input).endsWith("/exec")) return resolve(Response.json({ sandbox: { id: "sb-1" } }));
        init?.signal?.addEventListener("abort", () => reject(new Error("aborted")));
        setTimeout(() => resolve(stream(event("exit", ENDED))), 200);
      }),
  });
  const sandbox = await client.sandboxes.connect("sb-1");
  expect((await sandbox.exec("sleep 1", { timeoutSeconds: 1 })).exitCode).toBe(0);
  await expect(sandbox.exec("sleep 1")).rejects.toBeInstanceOf(SandboxError);
});
