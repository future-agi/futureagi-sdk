#!/usr/bin/env bash
# The package as a user installs it: pack the built package, install the tarball into an empty
# project, compile consumer/*.mts against it (type-level: every public call there must
# type-check from the published .d.ts files, not from this repository's sources), then load it
# as ESM and as CommonJS. Run after `pnpm run build`; CI runs it on every pull request.
# An optional existing tarball qualifies those exact retained bytes without repacking.
set -euo pipefail

[ "$#" -le 1 ] || { echo "usage: check-consumer.sh [package.tgz]" >&2; exit 2; }
pkg=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

if [ "$#" -eq 1 ]; then
  [ -f "$1" ] || { echo "package tarball not found: $1" >&2; exit 1; }
  tarball=package.tgz
  cp -- "$1" "$work/$tarball"
else
  [ -d "$pkg/dist/esm" ] || { echo "build first: pnpm run build" >&2; exit 1; }
  tarball=$(cd "$pkg" && npm pack --ignore-scripts --pack-destination "$work" 2>/dev/null | tail -1)
fi
cd "$work"
npm init -y >/dev/null
npm install --no-audit --no-fund --silent "./$tarball" "typescript@5.6.3" "esbuild@0.25.9"
if node -e 'require.resolve("@opentelemetry/api")' >/dev/null 2>&1; then
  echo "consumer unexpectedly installed the optional OpenTelemetry peer" >&2
  exit 1
fi
cp "$pkg"/consumer/*.mts "$pkg"/consumer/*.cts "$pkg"/consumer/*.mjs "$pkg"/consumer/tsconfig.json .
# Every TypeScript example of the generated reference, and its documented imports, as one
# more consumer module: an example that does not compile against the packed package fails here.
node "$pkg/scripts/docs-examples.mjs" "$pkg/../../docs/sdk-reference" docs-examples.mts
# The package README's prompt and API overview examples, compiled the same way.
node "$pkg/scripts/readme-examples.mjs" "$pkg/README.md" .

# Compile each self-contained README example as its own consumer module.
readme_example() {
  awk -v heading="$1" '
    /^#/ && !code { section = ($0 == heading) }
    section && /^```ts$/ { code = 1; next }
    code && /^```$/ { complete = 1; exit }
    code { print; lines++ }
    END { if (!complete || !lines) exit 1 }
  ' node_modules/@future-agi/sdk/README.md > "$2" || { echo "Missing README example: $1" >&2; return 1; }
}
readme_example '### 1. Create a dataset & add rows' readme-dataset.mts
readme_example '## Error handling' readme-error-handling.mts

echo "consumer: NodeNext tsc against $tarball"
npx tsc -p tsconfig.json
echo "consumer: Bundler tsc against $tarball"
npx tsc -p tsconfig.json --module ESNext --moduleResolution Bundler
node context-consumer.mjs
echo "consumer: browser bundle of the platform client"
node browser-bundle.mjs

echo "consumer: ESM import"
node --input-type=module -e '
  import { Client, platform } from "@future-agi/sdk";
  import { Datasets } from "@future-agi/sdk/platform";
  const c = new Client({ apiKey: "x", secretKey: "y", baseUrl: "http://127.0.0.1:9", maxRetries: 0, timeout: 500 });
  if (!(c.datasets instanceof Datasets) || typeof c.knowledgeBases.create !== "function" || typeof c.fileKnowledgeBases.files.list !== "function") throw new Error("resources missing");
  if (typeof platform.Client !== "function") throw new Error("platform namespace missing");
'
echo "consumer: a real HTTP 429 is caught as the documented platform RateLimitError"
node --input-type=module -e '
  import http from "node:http";
  import { Client } from "@future-agi/sdk";
  import { RateLimitError, APIError } from "@future-agi/sdk/platform";
  const server = http.createServer((req, res) => { res.writeHead(429, { "content-type": "application/json", "retry-after": "0" }); res.end(JSON.stringify({ detail: "slow down" })); });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const c = new Client({ apiKey: "x", secretKey: "y", baseUrl: `http://127.0.0.1:${server.address().port}`, maxRetries: 0, timeout: 2000 });
  try {
    await c.account.whoami();
    throw new Error("expected a 429 to throw");
  } catch (error) {
    if (!(error instanceof RateLimitError) || !(error instanceof APIError) || error.status !== 429) throw new Error(`429 did not surface as the platform RateLimitError: ${error}`);
  } finally {
    server.close();
  }
'
echo "consumer: CommonJS require"
node -e '
  const { Client } = require("@future-agi/sdk");
  const { Datasets } = require("@future-agi/sdk/platform");
  const c = new Client({ apiKey: "x", secretKey: "y", baseUrl: "http://127.0.0.1:9", maxRetries: 0, timeout: 500 });
  if (!(c.datasets instanceof Datasets)) throw new Error("@future-agi/sdk/platform does not export the resource classes");
'
echo "consumer: snapshot exports (ESM and CommonJS)"
node --input-type=module -e '
  import { createRequire } from "node:module";
  import { ContextClient as RootContextClient, SkillsClient as RootSkillsClient } from "@future-agi/sdk";
  import { ContextClient, ContextSnapshot } from "@future-agi/sdk/context";
  import { SkillsClient } from "@future-agi/sdk/skills";
  if (RootContextClient !== ContextClient || RootSkillsClient !== SkillsClient || typeof ContextSnapshot !== "function") throw new Error("ESM snapshot exports missing");
  const require = createRequire(import.meta.url);
  const root = require("@future-agi/sdk");
  const contexts = require("@future-agi/sdk/context");
  const skills = require("@future-agi/sdk/skills");
  if (root.ContextClient !== contexts.ContextClient || root.SkillsClient !== skills.SkillsClient || typeof contexts.ContextSnapshot !== "function") throw new Error("CommonJS snapshot exports missing");
'
echo "consumer: sandbox exports and license metadata (ESM and CommonJS)"
node --input-type=module -e '
  import fs from "node:fs";
  import path from "node:path";
  import { createRequire } from "node:module";
  import { FutureAGIClient, Sandbox, SandboxError } from "@future-agi/sdk";
  import { FutureAGIClient as SubClient, Sandbox as SubSandbox } from "@future-agi/sdk/sandbox";
  if (FutureAGIClient !== SubClient || Sandbox !== SubSandbox || typeof SandboxError !== "function") {
    throw new Error("ESM sandbox / FutureAGIClient exports missing");
  }
  const require = createRequire(import.meta.url);
  const root = require("@future-agi/sdk");
  const sub = require("@future-agi/sdk/sandbox");
  if (root.FutureAGIClient !== sub.FutureAGIClient || root.Sandbox !== sub.Sandbox) {
    throw new Error("CommonJS sandbox / FutureAGIClient exports missing");
  }
  const pkgDir = path.resolve("node_modules/@future-agi/sdk");
  const pkgJson = JSON.parse(fs.readFileSync(path.join(pkgDir, "package.json"), "utf8"));
  if (pkgJson.license !== "Apache-2.0") throw new Error(`Expected license Apache-2.0, got ${pkgJson.license}`);
  for (const lf of ["LICENSE", "NOTICE"]) {
    if (!fs.existsSync(path.join(pkgDir, lf))) throw new Error(`Packed npm tarball missing ${lf}`);
  }
'
echo "consumer: experiment test reporter flow (ESM and CommonJS)"
node --input-type=module -e '
  import fs from "node:fs";
  import os from "node:os";
  import path from "node:path";
  import { createRequire } from "node:module";
  import {
    VitestExperimentReporter,
    JestExperimentReporter,
    recordExperimentResult,
    clearExperimentAttachments,
  } from "@future-agi/sdk/experiments/reporter";

  clearExperimentAttachments();
  const outFile = path.join(os.tmpdir(), `fi-consumer-reporter-${Date.now()}.json`);
  try {
    recordExperimentResult("suite.spec.ts::math > adds", {
      inputs: { a: 2, b: 2 },
      output: 4,
      expected: 4,
      scores: { exact: 1.0 },
    });
    const vitestRep = new VitestExperimentReporter({ name: "consumer-vitest", outputFile: outFile, dryRun: true });
    const report = await vitestRep.onFinished([
      {
        name: "suite.spec.ts",
        type: "suite",
        file: { filepath: "suite.spec.ts" },
        tasks: [
          {
            id: "suite.spec.ts::math > adds",
            name: "adds",
            fullName: "math > adds",
            type: "test",
            result: { state: "pass", duration: 5 },
          },
        ],
      },
    ]);
    if (report.results.length !== 1 || report.results[0].inputs.a !== 2 || report.results[0].output !== 4) {
      throw new Error("Vitest reporter failed to preserve test inputs/outputs");
    }
    if (report.results[0].scores.exact?.score !== 1.0 || report.provenance.framework !== "vitest") {
      throw new Error("Vitest reporter failed to preserve scores/provenance");
    }
    const persisted = JSON.parse(fs.readFileSync(outFile, "utf8"));
    if (persisted.runId !== report.runId || persisted.uploadResult?.uploaded !== false) {
      throw new Error("Persisted reporter JSON mismatch");
    }

    const require = createRequire(import.meta.url);
    const cjs = require("@future-agi/sdk/experiments/reporter");
    const jestRep = new cjs.JestExperimentReporter({ name: "consumer-jest", dryRun: true });
    jestRep.onTestResult({}, {
      testFilePath: "suite.test.ts",
      testResults: [{ fullName: "math adds", title: "adds", status: "passed", duration: 3 }],
    });
    const jestReport = await jestRep.onRunComplete();
    if (jestReport.provenance.framework !== "jest" || jestReport.summary.passed !== 1) {
      throw new Error("CJS Jest reporter smoke flow failed");
    }
  } finally {
    clearExperimentAttachments();
    if (fs.existsSync(outFile)) fs.unlinkSync(outFile);
  }
'
echo "consumer: ok"
