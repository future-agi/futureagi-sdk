/** The platform client also runs where Node's modules for files and processes do not exist (browsers, edge runtimes). */
import type { ExperimentRunFields } from "../resources/experiments";

const NODE_ONLY = ["child_process", "node:child_process", "fs", "node:fs", "fs/promises", "node:fs/promises"];

beforeEach(() => jest.resetModules());
afterEach(() => NODE_ONLY.forEach((name) => jest.dontMock(name)));

const fields = { experimentId: "exp-1", runId: "run-1", datasetId: "ds-1", raw: {} } as unknown as ExperimentRunFields;
const transport = { config: { baseUrl: "https://app.example.com" } } as never;

test("the client loads without them", () => {
  for (const name of NODE_ONLY) {
    jest.doMock(name, () => {
      throw new Error(`${name} was loaded`);
    });
  }
  const { Client } = require("../index") as typeof import("../index");
  expect(new Client({ apiKey: "a", secretKey: "b", baseUrl: "https://api.example.com" }).experiments).toBeDefined();
}, 30_000);

test("open() names the way out in a runtime that cannot start a program", async () => {
  for (const name of ["child_process", "node:child_process"]) jest.doMock(name, () => ({}));
  const { ExperimentRun, Experiments } = require("../resources/experiments") as typeof import("../resources/experiments");
  await expect(new ExperimentRun(new Experiments(transport), fields).open()).rejects.toThrow("opener");
});

test("open() starts the opener of the system, and rejects when that cannot start", async () => {
  const unref = jest.fn();
  const spawn = jest.fn((..._args: unknown[]) => ({ unref }));
  for (const name of ["child_process", "node:child_process"]) jest.doMock(name, () => ({ spawn }));
  const { ExperimentRun, Experiments } = require("../resources/experiments") as typeof import("../resources/experiments");
  const run = new ExperimentRun(new Experiments(transport), fields);

  const url = await run.open();
  expect(url).toContain("/experiment/exp-1/traces");
  expect(spawn.mock.calls[0]?.[1]).toContain(url);
  expect(unref).toHaveBeenCalled();

  spawn.mockImplementation(() => {
    throw new Error("no opener");
  });
  await expect(run.open()).rejects.toThrow("no opener");
});
