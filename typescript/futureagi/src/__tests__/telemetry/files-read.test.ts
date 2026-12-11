import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { homedir, userInfo } from "node:os";
import { join } from "node:path";
import { context, trace, SpanStatusCode } from "@opentelemetry/api";
import { AsyncLocalStorageContextManager } from "@opentelemetry/context-async-hooks";
import { BasicTracerProvider, InMemorySpanExporter, SimpleSpanProcessor } from "@opentelemetry/sdk-trace-base";
import type { ReadableSpan } from "@opentelemetry/sdk-trace-base";
import { ContextSnapshot, manifestDigest, SnapshotIntegrityError, VerifiedSnapshot } from "../../context/snapshot";
import type { FileMetadata, SnapshotIdentity, SnapshotManifest, SnapshotSource } from "../../context/types";
import { configure, declareSkill, FutureAGISkillsSpanProcessor } from "../../telemetry";
import type { LockedSkill } from "../../telemetry";
import * as filesReadModule from "../../telemetry/files-read";
import { checkedFilesRead, codepointOrder, DROPPED, FILES_READ_MAX, FILES_READ_PREFIX, filesReadAttrs, MAX_FILES, ORDINAL, UNMANAGED, validOrdinals, versionPaths } from "../../telemetry/files-read";
import { PROCESSOR_KEY, REGISTRY_KEY } from "../../telemetry/otel";
import type { TraceRegistry } from "../../telemetry/registry";

const ID = "11111111-1111-4111-8111-111111111111";
const VERSION = "22222222-2222-4222-8222-222222222222";
const CTX = "33333333-3333-4333-8333-333333333333";
const BILLING_ID = "44444444-4444-4444-8444-444444444444";
const BILLING_VERSION = "55555555-5555-4555-8555-555555555555";
const LOCK_VERSION = "66666666-6666-4666-8666-666666666666";
const LEASE = { resolutionId: "synthetic-lease-never-export", resolutionExpiresAt: "2099-01-01T00:00:00Z" };

type Expected = { attributes: Record<string, unknown>; canonical: string; sdk?: { via: string; root_file: boolean } } | null;
type Step = { read_file?: string; read_all?: boolean; batch?: string[]; expect: Expected };
type Vector = { name: string; kind: "sdk" | "builder"; files: string[]; steps: Step[] };
type Golden = {
  max_entries: number;
  privacy_fuzz: { dirs: string[]; owners: string[]; customers: string[]; extensions: string[] };
  invalid_files_read: Record<string, unknown>[];
  vectors: Vector[];
};
const FIXTURE_PATH = join(__dirname, "vectors/files_read_v1.json");
const fixtureText = readFileSync(FIXTURE_PATH, "utf8");
const golden = JSON.parse(fixtureText) as Golden;
const vectors = golden.vectors;
const sdkVectors = vectors.filter((vector) => vector.kind === "sdk");
const invalid = golden.invalid_files_read;

function sha(text: string): string { return createHash("sha256").update(text).digest("hex"); }
function metadata(texts: Readonly<Record<string, string>>, order: readonly string[]): FileMetadata[] {
  return order.map((path) => ({ path, sha256: sha(texts[path]), sizeBytes: Buffer.byteLength(texts[path]) }));
}
function sourceFor(texts: Readonly<Record<string, string>>, identity: SnapshotIdentity) {
  const chunk = jest.fn(async (_id: unknown, path: string) => ({ path, sha256: sha(texts[path]), size_bytes: Buffer.byteLength(texts[path]), text: texts[path], total_chars: Array.from(texts[path]).length, offset: 0, next_offset: null, eof: true, resource_id: identity.resourceId, version_id: identity.versionId, digest: identity.digest }));
  const source: SnapshotSource = { resolve: jest.fn(), manifest: jest.fn(), chunk };
  return { source, chunk };
}
/** A skill snapshot built directly in server order; file i holds "synthetic file i". */
function snapshotOf(paths: readonly string[], digestOverride?: string) {
  const texts: Record<string, string> = {};
  paths.forEach((path, i) => { texts[path] = `synthetic file ${i}`; });
  const files = metadata(texts, paths);
  const manifest: SnapshotManifest = {
    identity: { kind: "skill", resourceId: ID, versionId: VERSION, version: 3, name: "refund", digest: digestOverride ?? manifestDigest(files) },
    requested: { label: "production" }, lease: LEASE, files,
  };
  const { source, chunk } = sourceFor(texts, manifest.identity);
  return { snapshot: new ContextSnapshot(manifest, source), texts, chunk, manifest };
}
function canonicalJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  if (value !== null && typeof value === "object") return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${canonicalJson((value as Record<string, unknown>)[key])}`).join(",")}}`;
  return JSON.stringify(value);
}
interface Link { readonly mount: string; readonly skillId: string; readonly versionId: string; readonly paths: readonly string[] }
/** An agent context whose descriptor links each child skill; links are given sorted by mount. */
function contextOf(links: readonly Link[], order?: readonly string[]) {
  const texts: Record<string, string> = { "AGENTS.md": "support instructions" };
  const descriptorLinks = links.map((link) => {
    const child: Record<string, string> = {};
    link.paths.forEach((path, i) => { child[path] = `synthetic file ${i}`; texts[`${link.mount}${path}`] = child[path]; });
    return { mount: link.mount, skill_id: link.skillId, version_id: link.versionId, version: 3, digest: manifestDigest(metadata(child, link.paths)), requested: { version: 3 } };
  });
  texts[".futureagi/context.json"] = canonicalJson({ schema: 1, kind: "agent_context", name: "support", entrypoint: "AGENTS.md", owned_paths: ["AGENTS.md"], links: descriptorLinks });
  const files = metadata(texts, order ?? Object.keys(texts));
  const manifest: SnapshotManifest = {
    identity: { kind: "agent_context", resourceId: ID, versionId: CTX, version: 3, name: "support", digest: manifestDigest(files) },
    requested: { label: "production" }, lease: LEASE, files,
  };
  const { source, chunk } = sourceFor(texts, manifest.identity);
  return { snapshot: new ContextSnapshot(manifest, source), texts, chunk, manifest };
}
/** Only the files_read keys, sorted by code point, as compact JSON. */
function canonical(attrs: object): string {
  const sorted: Record<string, unknown> = {};
  const entries = Object.entries(attrs).filter(([key]) => key.startsWith(FILES_READ_PREFIX));
  for (const [key, value] of entries.sort(([a], [b]) => codepointOrder(a, b)))
    sorted[key] = Array.isArray(value) ? [...value] : value;
  return JSON.stringify(sorted);
}
function readsOf(step: Step, version: readonly string[]): readonly string[] {
  if (step.read_file !== undefined) return [step.read_file];
  if (step.read_all) return version;
  return step.batch ?? [];
}
function corpus(): string[] {
  const { dirs, owners, customers, extensions } = golden.privacy_fuzz;
  const paths = ["SKILL.md"];
  for (const dir of dirs)
    for (const owner of owners)
      for (const customer of customers)
        for (const extension of extensions) paths.push(`${dir}/${owner}/${customer}-notes${extension}`);
  return paths;
}
function username(): string {
  try { return userInfo().username; } catch { return ""; }
}
function filesReadKeys(span: ReadableSpan): string[] {
  return Object.keys(span.attributes).filter((key) => key.startsWith(FILES_READ_PREFIX));
}
/** No path text on any span; only the three keys; ordinals cover the version exactly once. */
function assertNoPath(spans: readonly ReadableSpan[], size: number): void {
  const { dirs, owners, customers, extensions } = golden.privacy_fuzz;
  const words = [...dirs, ...owners, ...customers].map((word) => word.toLowerCase());
  const user = username();
  const needles = ["/", "\\", "-notes", ...extensions, homedir(), ...(user.length >= 3 && !/^[0-9a-f]+$/i.test(user) ? [user] : [])]
    .filter((needle) => needle.length > 0);
  const ordinals: number[] = [];
  for (const span of spans) {
    for (const [key, value] of Object.entries(span.attributes)) {
      const strings = typeof value === "string" ? [value]
        : Array.isArray(value) ? (value as readonly unknown[]).filter((item): item is string => typeof item === "string") : [];
      for (const text of strings) {
        for (const needle of needles) expect(text).not.toContain(needle);
        for (const word of words) expect(text.toLowerCase()).not.toContain(word);
      }
      if (!key.startsWith(FILES_READ_PREFIX)) continue;
      expect([ORDINAL, DROPPED, UNMANAGED]).toContain(key);
      if (key === ORDINAL) {
        for (const item of value as number[]) {
          expect(Number.isSafeInteger(item) && item >= 0 && item < size).toBe(true);
          ordinals.push(item);
        }
      } else expect(Number.isSafeInteger(value)).toBe(true);
    }
  }
  expect([...ordinals].sort((a, b) => a - b)).toEqual(Array.from({ length: size }, (_, i) => i));
}

let exporter: InMemorySpanExporter;
let provider: BasicTracerProvider;
let manager: AsyncLocalStorageContextManager;
beforeEach(() => {
  trace.disable(); context.disable();
  const globals = globalThis as unknown as Record<symbol, unknown>;
  delete globals[REGISTRY_KEY]; delete globals[PROCESSOR_KEY];
  delete process.env.FI_SKILLS_TRACING;
  configure({ skillsTracing: "on" });
  exporter = new InMemorySpanExporter();
  provider = new BasicTracerProvider({ spanProcessors: [new FutureAGISkillsSpanProcessor(), new SimpleSpanProcessor(exporter)] });
  manager = new AsyncLocalStorageContextManager().enable();
  context.setGlobalContextManager(manager);
  trace.setGlobalTracerProvider(provider);
  jest.spyOn(console, "info").mockImplementation(() => undefined);
});
afterEach(async () => {
  jest.restoreAllMocks();
  configure(); trace.disable(); context.disable(); manager.disable();
  await provider.shutdown(); delete process.env.FI_SKILLS_TRACING;
});
function loads() { return exporter.getFinishedSpans().filter((span) => span.name === "skill.load"); }
async function request(callback: () => Promise<void>) {
  return provider.getTracer("test").startActiveSpan("request", async (span) => {
    try { await callback(); } finally { span.end(); }
  });
}
/** The active trace's history, read through the published registry in on mode. */
function currentHistory() {
  const traceId = trace.getActiveSpan()!.spanContext().traceId;
  return (globalThis as unknown as Record<symbol, TraceRegistry>)[REGISTRY_KEY].state(traceId)!.history;
}

it("fixture constants", () => {
  expect(golden.max_entries).toBe(FILES_READ_MAX);
  expect(FILES_READ_MAX).toBe(32);
  expect(/[0-9a-f]{64}/.test(fixtureText)).toBe(false);
  expect(fixtureText).not.toContain("sha256");
});

it("MAX_FILES mirrors the snapshot limit", () => {
  const source = readFileSync(join(__dirname, "..", "..", "context", "snapshot.ts"), "utf8");
  const match = /^const MAX_FILES = (\d+);/m.exec(source);
  expect(match).not.toBeNull();
  expect(Number((match as RegExpExecArray)[1])).toBe(MAX_FILES);
});

it.each(vectors)("files_read builder vector $name", (vector) => {
  const version = versionPaths(vector.files.map((path) => ({ path })));
  let recorded = BigInt(0);
  let seen = new Set<string>();
  for (const step of vector.steps) {
    const built = filesReadAttrs(version, readsOf(step, version), recorded, seen);
    if (step.expect === null) {
      expect(built).toBeUndefined();
      continue;
    }
    if (!built) throw new Error(`no result for a step of ${vector.name}`);
    expect(built.attrs).toEqual(step.expect.attributes);
    expect(canonical(built.attrs)).toBe(step.expect.canonical);
    recorded |= built.keptBits;
    seen = new Set([...seen, ...built.newUnmanaged]);
  }
});

it.each(sdkVectors)("files_read vector $name", async (vector) => {
  const { snapshot } = snapshotOf(vector.files);
  await request(async () => {
    for (const step of vector.steps) {
      const before = loads().length;
      if (step.read_file !== undefined) await snapshot.readFile(step.read_file);
      else await snapshot.readAll();
      const fresh = loads().slice(before);
      if (step.expect === null) {
        expect(fresh).toHaveLength(0);
        continue;
      }
      expect(fresh).toHaveLength(1);
      const attributes = fresh[0].attributes;
      expect(canonical(attributes)).toBe(step.expect.canonical);
      expect(attributes["fi.skill.load.via"]).toBe(step.expect.sdk?.via);
      expect(attributes["fi.skill.load.root_file"]).toBe(step.expect.sdk?.root_file);
      expect(attributes["fi.skill.version_id"]).toBe(VERSION);
    }
  });
  for (const span of exporter.getFinishedSpans().filter((span) => span.name !== "skill.load")) expect(filesReadKeys(span)).toEqual([]);
});

it("vector copy is byte-identical to the Python copy", () => {
  const python = readFileSync(join(__dirname, "../../../../../python/tests/telemetry/vectors/files_read_v1.json"));
  expect(readFileSync(FIXTURE_PATH).equals(python)).toBe(true);
});

it.each(invalid)("checkedFilesRead rejects %#", async (entry) => {
  expect(checkedFilesRead(entry)).toBeUndefined();
  const { snapshot } = snapshotOf(["SKILL.md", "reference/policy.md"]);
  jest.spyOn(filesReadModule, "filesReadAttrs").mockReturnValue({ attrs: entry as never, keptBits: BigInt(1), newUnmanaged: new Set<string>() });
  await request(async () => {
    expect(await snapshot.readFile("SKILL.md")).toBe("synthetic file 0");
    expect(currentHistory().filesRead.size).toBe(0);
  });
  expect(loads()).toHaveLength(0);
});

it("malformed input gives no result", () => {
  const many = Array.from({ length: 1001 }, (_, i) => `f${String(i).padStart(4, "0")}`);
  expect(filesReadAttrs(["b", "a"], ["a"])).toBeUndefined();
  expect(filesReadAttrs(["a", "a"], ["a"])).toBeUndefined();
  expect(filesReadAttrs([], ["a"])).toBeUndefined();
  expect(filesReadAttrs(many, ["f0000"])).toBeUndefined();
  expect(filesReadAttrs(["a", "b"], ["a", 1 as unknown as string])).toBeUndefined();
  expect(filesReadAttrs(["a", "b"], ["a"], BigInt(-1))).toBeUndefined();
  expect(validOrdinals([true], 4)).toBe(false);
  expect(validOrdinals([-1], 4)).toBe(false);
  expect(validOrdinals([4], 4)).toBe(false);
  expect(validOrdinals([1, 1], 4)).toBe(false);
  expect(validOrdinals(Array.from({ length: 33 }, (_, i) => i), 200)).toBe(false);
  expect(validOrdinals(["0"], 4)).toBe(false);
});

it("ordinal 999 of a 1000-file skill is exported", async () => {
  const paths = ["SKILL.md", ...Array.from({ length: 999 }, (_, i) => `ref/f${String(i).padStart(3, "0")}.md`)];
  const { snapshot, texts } = snapshotOf(paths);
  await request(async () => {
    expect(await snapshot.readFile("ref/f998.md")).toBe(texts["ref/f998.md"]);
  });
  expect(loads()).toHaveLength(1);
  expect(loads()[0].attributes[ORDINAL]).toEqual([999]);
  expect(loads()[0].attributes[DROPPED]).toBeUndefined();
});

it.each(["versionPaths", "filesReadAttrs"] as const)("builder failure keeps bytes (%s)", async (name) => {
  const consoleSpies = (["debug", "error", "info", "log", "warn"] as const).map((method) => jest.spyOn(console, method).mockImplementation(() => undefined));
  const { snapshot } = snapshotOf(["SKILL.md", "reference/policy.md"]);
  const spy = jest.spyOn(filesReadModule, name).mockImplementation(() => { throw new Error("builder-secret"); });
  await request(async () => {
    expect(await snapshot.readFile("SKILL.md")).toBe("synthetic file 0");
    expect(loads()).toHaveLength(0);
    expect(currentHistory().filesRead.size).toBe(0);
    spy.mockRestore();
    expect(await snapshot.readFile("SKILL.md")).toBe("synthetic file 0");
  });
  expect(loads()).toHaveLength(1);
  expect(loads()[0].attributes[ORDINAL]).toEqual([0]);
  for (const consoleSpy of consoleSpies)
    expect(consoleSpy.mock.calls.flat().map((item) => String(item)).join("\n")).not.toContain("builder-secret");
});

it.each(["singles_first", "read_all_first"] as const)("never emits a path (fuzzed, %s)", async (order) => {
  const paths = corpus();
  expect(paths).toHaveLength(121);
  const version = versionPaths(paths.map((path) => ({ path })));
  const { snapshot } = snapshotOf(paths);
  await request(async () => {
    if (order === "read_all_first") {
      await snapshot.readAll();
      expect(loads()).toHaveLength(1);
      expect(loads()[0].attributes[ORDINAL]).toEqual(Array.from({ length: 32 }, (_, i) => i));
      expect(loads()[0].attributes[DROPPED]).toBe(89);
    }
    for (const path of paths) {
      const ordinal = version.indexOf(path);
      const before = loads().length;
      await snapshot.readFile(path);
      const fresh = loads().slice(before);
      if (order === "read_all_first" && ordinal < 32) expect(fresh).toHaveLength(0);
      else {
        expect(fresh).toHaveLength(1);
        expect(fresh[0].attributes[ORDINAL]).toEqual([ordinal]);
      }
    }
    if (order === "singles_first") {
      const before = loads().length;
      await snapshot.readAll();
      expect(loads()).toHaveLength(before);
    }
  });
  expect(loads()).toHaveLength(order === "singles_first" ? 121 : 90);
  assertNoPath(exporter.getFinishedSpans(), 121);
});

it("never emits a path through a linked context (fuzzed)", async () => {
  const paths = corpus();
  const version = versionPaths(paths.map((path) => ({ path })));
  const { snapshot, manifest } = contextOf([{ mount: "skills/refund/", skillId: ID, versionId: VERSION, paths }]);
  expect(manifest.files).toHaveLength(123);
  await request(async () => {
    await snapshot.readAll();
    expect(loads()).toHaveLength(0);
    for (const path of paths) {
      const before = loads().length;
      await snapshot.readFile(`skills/refund/${path}`);
      const fresh = loads().slice(before);
      expect(fresh).toHaveLength(1);
      expect(fresh[0].attributes[ORDINAL]).toEqual([version.indexOf(path)]);
    }
  });
  assertNoPath(exporter.getFinishedSpans(), 121);
});

it("an unmanaged builder batch yields only the count", () => {
  const vector = vectors.find((item) => item.name === "unmanaged_only_builder")!;
  const version = versionPaths(vector.files.map((path) => ({ path })));
  const built = filesReadAttrs(version, vector.steps[0].batch ?? []);
  if (!built) throw new Error("no result for an unmanaged batch");
  expect(Object.keys(built.attrs)).toEqual([UNMANAGED]);
  expect(built.attrs[UNMANAGED]).toBe(2);
  const text = canonical(built.attrs);
  for (const word of ["private", "customer", "notes", "outside", "/"]) expect(text).not.toContain(word);
});

it("an unmanaged SDK read is a failure without files_read", async () => {
  const { snapshot } = snapshotOf(["SKILL.md", "reference/policy.md"]);
  await request(async () => {
    await expect(snapshot.readFile("private/customer-notes.md")).rejects.toBeInstanceOf(SnapshotIntegrityError);
  });
  expect(loads()).toHaveLength(1);
  expect(loads()[0].status.code).toBe(SpanStatusCode.ERROR);
  expect(loads()[0].attributes["error.type"]).toBe("integrity");
  expect(filesReadKeys(loads()[0])).toEqual([]);
  expect(JSON.stringify(loads()[0].attributes)).not.toContain("customer");
});

it("over the cap: 32 entries and dropped_count", async () => {
  const vector = vectors.find((item) => item.name === "over_limit_read_all")!;
  expect(vector.files).toHaveLength(38);
  const { snapshot } = snapshotOf(vector.files);
  await request(async () => { await snapshot.readAll(); });
  expect(loads()).toHaveLength(1);
  const attributes = loads()[0].attributes;
  const ordinal = attributes[ORDINAL] as number[];
  expect(ordinal).toEqual(Array.from({ length: 32 }, (_, i) => i));
  expect(ordinal.every((item) => Number.isSafeInteger(item))).toBe(true);
  expect(attributes[DROPPED]).toBe(6);
  expect(attributes[UNMANAGED]).toBeUndefined();
});

it("declared and failed loads carry no files_read", async () => {
  const { snapshot, chunk, manifest, texts } = snapshotOf(["SKILL.md", "reference/policy.md"]);
  const verified = new VerifiedSnapshot(manifest, texts);
  const locked: LockedSkill = { kind: "skill", resourceId: ID, versionId: LOCK_VERSION, name: "refund", version: 4, digest: manifest.identity.digest, requested: { version: 4 } };
  chunk.mockRejectedValue(new SnapshotIntegrityError("x"));
  await request(async () => {
    declareSkill(verified);
    declareSkill(locked);
    await expect(snapshot.readFile("SKILL.md")).rejects.toBeInstanceOf(SnapshotIntegrityError);
  });
  expect(loads()).toHaveLength(3);
  expect(loads().map((span) => span.attributes["fi.skill.load.evidence"])).toEqual(["declared", "declared", undefined]);
  expect(loads()[2].attributes["error.type"]).toBe("integrity");
  for (const span of loads()) expect(filesReadKeys(span)).toEqual([]);
});

it("linked ordinals: unsorted manifest, child before SKILL.md, two links", async () => {
  const { snapshot } = contextOf([
    { mount: "skills/billing/", skillId: BILLING_ID, versionId: BILLING_VERSION, paths: ["SKILL.md", "z.md"] },
    { mount: "skills/refund/", skillId: ID, versionId: VERSION, paths: ["A.md", "SKILL.md", "reference/policy.md"] },
  ], ["AGENTS.md", "skills/refund/reference/policy.md", "skills/refund/SKILL.md", "skills/refund/A.md",
    "skills/billing/z.md", "skills/billing/SKILL.md", ".futureagi/context.json"]);
  const reads: [string, number, boolean, string][] = [
    ["skills/refund/SKILL.md", 1, true, VERSION],
    ["skills/refund/A.md", 0, false, VERSION],
    ["skills/billing/z.md", 1, false, BILLING_VERSION],
    ["skills/billing/SKILL.md", 0, true, BILLING_VERSION],
  ];
  await request(async () => {
    await snapshot.readAll();
    for (const [path, ordinal, root, versionId] of reads) {
      const before = loads().length;
      await snapshot.readFile(path);
      const fresh = loads().slice(before);
      expect(fresh).toHaveLength(1);
      expect(fresh[0].attributes).toMatchObject({ [ORDINAL]: [ordinal], "fi.skill.load.root_file": root, "fi.skill.version_id": versionId });
    }
    const before = loads().length;
    await snapshot.readFile("AGENTS.md");
    await snapshot.readFile(".futureagi/context.json");
    expect(loads()).toHaveLength(before);
  });
});

it("load_only shares files_read history", async () => {
  const { snapshot } = snapshotOf(["SKILL.md", "reference/policy.md"]);
  configure({ skillsTracing: "load_only" });
  await request(async () => {
    await snapshot.readFile("reference/policy.md");
    expect(loads()).toHaveLength(1);
    expect(loads()[0].attributes[ORDINAL]).toEqual([1]);
    configure({ skillsTracing: "on" });
    await snapshot.readFile("reference/policy.md");
    expect(loads()).toHaveLength(1);
    await snapshot.readFile("SKILL.md");
    expect(loads()).toHaveLength(2);
    expect(loads()[1].attributes[ORDINAL]).toEqual([0]);
  });
});

it("an unverified manifest emits no load", async () => {
  const paths = ["SKILL.md", "reference/policy.md"];
  const unverified = snapshotOf(paths, "sha256:" + "0".repeat(64));
  const verified = snapshotOf(paths);
  await request(async () => {
    expect(await unverified.snapshot.readFile("SKILL.md")).toBe("synthetic file 0");
    expect(loads()).toHaveLength(0);
    expect(currentHistory().filesRead.size).toBe(0);
    await verified.snapshot.readFile("SKILL.md");
  });
  expect(loads()).toHaveLength(1);
  expect(loads()[0].attributes[ORDINAL]).toEqual([0]);
});

it("history is one bigint per version and evidence", async () => {
  const paths = ["SKILL.md", ...Array.from({ length: 199 }, (_, i) => `ref/f${String(i).padStart(3, "0")}.md`)];
  const { snapshot } = snapshotOf(paths);
  await request(async () => {
    for (const path of paths) await snapshot.readFile(path);
    const history = currentHistory();
    expect(history.filesRead.size).toBe(1);
    expect(history.filesRead.get(`${VERSION}:delivered`)).toBe((BigInt(1) << BigInt(200)) - BigInt(1));
    expect(history.loads.size).toBe(0);
  });
  expect(loads()).toHaveLength(200);
});
