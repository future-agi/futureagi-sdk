// Run from an isolated npm fixture with the three locally built tarballs installed.
// No remote exporters or application credentials: all spans stay in memory.
// Checks that fi.skill.files_read.* passes through traceAI's fi-core export unchanged:
// a 33-file version read whole gives one skill.load with 32 ordinals and dropped_count 1.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { trace } from "@opentelemetry/api";
import { InMemorySpanExporter, SimpleSpanProcessor } from "@opentelemetry/sdk-trace-base";
import { register } from "@traceai/fi-core";
import { ContextSnapshot } from "@future-agi/sdk/context";
import { configure } from "@future-agi/sdk/telemetry";

const mode = process.argv[2];
assert.ok(["on", "load_only"].includes(mode));
configure({ skillsTracing: mode });
const exporter = new InMemorySpanExporter();
const provider = register({
  projectName: "synthetic-package-qualification",
  runtimeAttributes: true,
  spanProcessors: [new SimpleSpanProcessor(exporter)],
});
const sha = (text) => createHash("sha256").update(text).digest("hex");
const paths = ["SKILL.md", ...Array.from({ length: 32 }, (_, i) => `ref/f${String(i).padStart(3, "0")}.md`)];
const texts = Object.fromEntries(paths.map((path, i) => [path, `synthetic file ${i}`]));
const files = paths.map((path) => ({ path, sha256: sha(texts[path]), sizeBytes: Buffer.byteLength(texts[path]) }));
// ASCII paths: the default sort is code-point order.
const pairs = [...files].sort((a, b) => (a.path < b.path ? -1 : a.path > b.path ? 1 : 0)).map((f) => [f.path, f.sha256]);
const versionId = "33333333-3333-4333-8333-333333333333";
const identity = {
  kind: "skill", resourceId: "11111111-1111-4111-8111-111111111111",
  versionId, version: 1, name: "refund",
  digest: "sha256:" + sha(JSON.stringify(pairs)),
};
const snapshot = new ContextSnapshot({
  identity, requested: { label: "production" },
  lease: { resolutionId: "opaque", resolutionExpiresAt: "2099-01-01T00:00:00Z" },
  files,
}, {
  chunk: async (_identity, path) => {
    const text = texts[path];
    return {
      path, sha256: sha(text), size_bytes: Buffer.byteLength(text), text,
      total_chars: text.length, offset: 0, next_offset: null, eof: true,
      resource_id: identity.resourceId, version_id: versionId, digest: identity.digest,
    };
  },
});
try {
  await trace.getTracer("packed-sdk").startActiveSpan("request", async (span) => {
    try {
      const all = await snapshot.readAll();
      assert.equal(Object.keys(all.files).length, 33);
      trace.getTracer("packed-sdk").startSpan("after-load").end();
    } finally { span.end(); }
  });
  await provider.forceFlush();
  const spans = exporter.getFinishedSpans();
  const loads = spans.filter((span) => span.name === "skill.load");
  assert.equal(loads.length, 1);
  const ordinals = loads[0].attributes["fi.skill.files_read.ordinal"];
  assert.deepEqual(Array.from(ordinals), Array.from({ length: 32 }, (_, i) => i));
  assert.equal(loads[0].attributes["fi.skill.files_read.dropped_count"], 1);
  assert.equal(loads[0].attributes["fi.skill.files_read.unmanaged_count"], undefined);
  for (const other of spans.filter((span) => span.name !== "skill.load")) {
    assert.ok(Object.keys(other.attributes).every((key) => !key.startsWith("fi.skill.files_read.")));
  }
  console.log(`PASS packed files_read (${mode}): 32 ordinals and dropped_count 1 through fi-core`);
} finally { await provider.shutdown(); }
