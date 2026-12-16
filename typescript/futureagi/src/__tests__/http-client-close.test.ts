import { HttpClient } from "../api/auth";
import { HttpMethod } from "../api/types";

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((done) => { resolve = done; });
  return { promise, resolve };
}

class TestClient extends HttpClient {
  constructor(receive: (url: string) => Promise<void> | void) {
    super({ baseUrl: "https://example.invalid", maxWorkers: 1, maxQueue: 1, retryAttempts: 1 });
    this._axiosInstance.defaults.adapter = async (config) => {
      await receive(config.url!);
      return { config, data: null, headers: {}, status: 200, statusText: "OK" };
    };
  }
}

test("close drains running, queued, and capacity-waiting requests", async () => {
  const firstReceived = deferred();
  const releaseFirst = deferred();
  const sent: string[] = [];
  const completed: string[] = [];
  const client = new TestClient(async (url) => {
    sent.push(url);
    if (url === "/first") {
      firstReceived.resolve();
      await releaseFirst.promise;
    }
  });
  const get = (url: string) => client.request({ method: HttpMethod.GET, url }).then(() => completed.push(url));

  const first = get("/first");
  const queued = get("/queued");
  await firstReceived.promise;
  const waiting = get("/waiting");
  const sentBeforeClose = sent.slice();
  const close = client.close().then(() => completed.slice());
  const late = expect(get("/late")).rejects.toThrow("Executor has been shutdown");
  releaseFirst.resolve();

  const [completedAtClose] = await Promise.all([close, first, queued, waiting, late]);
  expect(sentBeforeClose).toEqual(["/first"]);
  expect(sent).toEqual(["/first", "/queued", "/waiting"]);
  expect(completedAtClose).toEqual(sent);
}, 5_000);

test("close waits for a request submitted in the same turn", async () => {
  const events: string[] = [];
  const client = new TestClient((url) => { events.push(url); });

  const request = client.request({ method: HttpMethod.GET, url: "/only" }).then(() => events.push("completed"));
  const close = client.close().then(() => events.push("closed"));

  await Promise.all([request, close]);
  expect(events).toEqual(["/only", "completed", "closed"]);
}, 5_000);
