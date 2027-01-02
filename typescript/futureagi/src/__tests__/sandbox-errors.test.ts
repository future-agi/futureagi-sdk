import {
  FutureAGIClient,
  Sandbox,
  SandboxConnectionError,
  SandboxError,
  SandboxHibernatedError,
  SandboxNotFoundError,
} from "../index";
import { Client } from "../platform";

const URL = "http://127.0.0.1:4100/omega/api";
const KEYS = { apiKey: "synthetic-key", secretKey: "synthetic-secret" };
const TOKEN = { platformToken: "synthetic-token" };

function refusal(status: number, message: string, detail: Record<string, unknown> = {}): () => Response {
  const error = { code: "conflict", message, detail };
  return () => Response.json({ error, code: "conflict", message }, { status });
}

const lost = (): Response => {
  throw new TypeError("synthetic loss");
};

/** Answers the first restores with a new sandbox and what follows with `answer`; other routes with a sandbox. */
function service(route: string, answer: () => Response, copies = 0) {
  let restored = 0;
  return async (input: string | globalThis.URL): Promise<Response> => {
    const last = String(input).split("/").pop()!;
    if (last === "restore" && restored < copies) return Response.json({ sandbox: { id: `sb-${++restored}` } });
    if (last === route) return answer();
    return Response.json(last === "snapshots" ? { snapshot: { id: "sn-1" } } : { sandbox: { id: "sb-0" } });
  };
}

const failureOf = (promise: Promise<unknown>): Promise<SandboxError> =>
  promise.then(
    () => Promise.reject(new Error("nothing was thrown")),
    (error) => error,
  );

describe.each([
  ["API keys", KEYS],
  ["a token", TOKEN],
])("with %s", (_, credentials) => {
  const open = (route: string, answer: () => Response, copies?: number) =>
    new FutureAGIClient({ ...credentials, platformBaseUrl: URL, maxRetries: 0, fetch: service(route, answer, copies) }).sandboxes.connect("sb-0");

  test.each([
    [refusal(409, "Sandbox is hibernated and could not resume.", { state: "hibernated" }), SandboxHibernatedError],
    [() => Response.json({ message: "Sandbox is hibernated" }, { status: 409 }), SandboxHibernatedError],
    [refusal(409, "Sandbox is destroyed. Resume a hibernated sandbox with /resume.", { state: "destroyed" }), SandboxError],
    [refusal(409, "4 active sandboxes (the limit is 4). Hibernate or destroy one first.", { limit: 4 }), SandboxError],
    [refusal(404, "Sandbox not found."), SandboxNotFoundError],
    [lost, SandboxConnectionError],
  ])("the error of a command, case %#", async (answer, type) => {
    const failure = await failureOf((await open("exec", answer)).exec("ls"));
    expect(failure.constructor).toBe(type);
    expect(failure.copies).toEqual([]);
  });

  test.each([lost, refusal(409, "the limit is 4"), () => Response.json({})])(
    "a fork that fails half way names the copies, case %#",
    async (answer) => {
      const failure = await failureOf((await open("restore", answer, 2)).fork(undefined, { count: 4 }));
      expect(failure).toBeInstanceOf(SandboxError);
      expect(failure.message).toContain("2 of 4 copies, still running: sb-1, sb-2");
      expect(failure.copies.map((copy) => copy.id)).toEqual(["sb-1", "sb-2"]);
      await failure.copies[0]!.delete();
    },
  );

  test("a fork without any copy", async () => {
    const failure = await failureOf((await open("restore", refusal(409, "the limit is 4"))).fork());
    expect(failure.copies).toEqual([]);
    expect(failure.message).not.toContain("copies");
  });
});

test("templates throws a sandbox error", async () => {
  const client = new Client({ ...KEYS, baseUrl: URL, maxRetries: 0, fetch: service("settings", lost) });
  await expect(Sandbox.templates({ client })).rejects.toBeInstanceOf(SandboxConnectionError);
});
