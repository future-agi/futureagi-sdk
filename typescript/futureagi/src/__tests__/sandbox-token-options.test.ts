import { FutureAGIClient, SandboxConnectionError, SandboxError } from "../index";
import type { FutureAGIClientConfig } from "../sandbox";

/** A token client whose server answers with `statuses` in turn (null: no answer), then with 200. */
function open(statuses: (number | null)[], config: FutureAGIClientConfig = {}, headers: Record<string, string> = { "retry-after": "0" }) {
  const sent: RequestInit[] = [];
  const client = new FutureAGIClient({
    platformToken: "synthetic-token",
    platformBaseUrl: "http://127.0.0.1:4100",
    ...config,
    fetch: async (_, init) => {
      sent.push(init!);
      const status = statuses.length > 0 ? statuses.shift()! : 200;
      if (status === null) throw new TypeError("synthetic loss");
      return Response.json({ sandboxes: [], id: "sb-1", message: "server words" }, { status, headers });
    },
  });
  return { sandboxes: client.sandboxes, sent };
}

test.each([[[503, 429]], [[null]]])("a read is sent again after %j", async (statuses) => {
  const failures = statuses.length;
  const { sandboxes, sent } = open([...statuses]);
  await sandboxes.list();
  expect(sent).toHaveLength(failures + 1);
});

test.each<[FutureAGIClientConfig, number | undefined, number]>([
  [{ maxRetries: 0 }, undefined, 1],
  [{ maxRetries: 0 }, 1, 2],
  [{}, 0, 1],
])("client %j, call maxRetries %p: %p requests", async (config, maxRetries, requests) => {
  const { sandboxes, sent } = open([503, 503, 503], config);
  await expect(sandboxes.list({}, { maxRetries })).rejects.toThrow("server words");
  expect(sent).toHaveLength(requests);
});

test("a change is sent once", async () => {
  const lost = open([null]);
  await expect(lost.sandboxes.create()).rejects.toBeInstanceOf(SandboxConnectionError);
  expect(lost.sent).toHaveLength(1);
  const failed = open([503]);
  await expect(failed.sandboxes.create()).rejects.toBeInstanceOf(SandboxError);
  expect(failed.sent).toHaveLength(1);
});

test("a read that the server asks to come back in 45 seconds is sent again then", async () => {
  jest.useFakeTimers();
  try {
    const { sandboxes, sent } = open([429], {}, { "retry-after": "45" });
    const answer = sandboxes.list();
    await jest.advanceTimersByTimeAsync(44_000);
    expect(sent).toHaveLength(1);
    await jest.advanceTimersByTimeAsync(1_000);
    await answer;
    expect(sent).toHaveLength(2);
  } finally {
    jest.useRealTimers();
  }
});

test("the idempotency key of the call is sent", async () => {
  const { sandboxes, sent } = open([]);
  await sandboxes.create({ options: { idempotencyKey: "key-1" } });
  expect(sent[0]!.headers).toMatchObject({ "Idempotency-Key": "key-1", Authorization: "Bearer synthetic-token" });
});
