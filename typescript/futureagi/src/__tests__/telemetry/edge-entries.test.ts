/**
 * The telemetry and platform entries also run on edge runtimes and in browsers. A Node module that one of their files
 * imports breaks the build of such an application. Reads the built files, so build the package before this suite.
 */
import { existsSync, readFileSync } from "node:fs";
import { isBuiltin } from "node:module";
import { dirname, join, relative } from "node:path";

const DIST = join(__dirname, "../../../dist");

// `import a from "x"`, `export { a } from "x"` and `import "x"`.
const STATIC_IMPORT = /^(?:import|export)\s(?:[^;"']*?\sfrom\s*)?["']([^"']+)["']/gm;
// The compiled imports start a line. A `require` in a function is an import on demand.
const STATIC_REQUIRE = /^\S.*?\brequire\(["']([^"']+)["']\)/gm;
const ON_DEMAND = /\b(?:import|require)\(\s*["']([^"']+)["']\s*\)/g;

interface Imports {
  /** Files of the package that load with the entry, relative to `dist`. */
  files: string[];
  /** Node modules that load with the entry, as "file: module". */
  node: string[];
  /** Node modules that a function of these files loads. */
  onDemand: string[];
}

function importsOf(format: "esm" | "src", entry: string): Imports {
  const seen = new Set<string>();
  const node = new Set<string>();
  const onDemand = new Set<string>();
  const queue = [join(DIST, format, entry, "index.js")];
  for (let file = queue.pop(); file !== undefined; file = queue.pop()) {
    if (seen.has(file)) continue;
    seen.add(file);
    const code = readFileSync(file, "utf8");
    const name = relative(join(DIST, format), file);
    const loaded = [...code.matchAll(format === "esm" ? STATIC_IMPORT : STATIC_REQUIRE)].map(([, from]) => from);
    for (const from of loaded) {
      if (isBuiltin(from)) node.add(`${name}: ${from}`);
      if (!from.startsWith(".")) continue;
      const path = join(dirname(file), from);
      queue.push([path, `${path}.js`, join(path, "index.js")].find((option) => option.endsWith(".js") && existsSync(option)) ?? path);
    }
    for (const [, from] of code.matchAll(ON_DEMAND)) {
      if (isBuiltin(from) && !loaded.includes(from)) onDemand.add(`${name}: ${from}`);
    }
  }
  return { files: [...seen].map((file) => relative(join(DIST, format), file)), node: [...node], onDemand: [...onDemand] };
}

describe.each(["esm", "src"] as const)("dist/%s", (format) => {
  test("the telemetry entry has no Node module", () => {
    const { files, node, onDemand } = importsOf(format, "telemetry");
    expect(files).toContain(join("telemetry", "files-read.js"));
    expect(node).toEqual([]);
    expect(onDemand).toEqual([]);
  });

  test("the platform entry loads no new Node module", () => {
    const { files, node } = importsOf(format, "platform");
    expect(files).toContain(join("utils", "plain-http.js"));
    // These two load on demand once "load the platform client without Node modules" is merged.
    const known = ["node:child_process", "node:fs"].map((name) => `${join("platform", "resources", "experiments.js")}: ${name}`);
    expect(node.filter((item) => !known.includes(item))).toEqual([]);
  });

  test("an entry that needs Node is recognized", () => {
    expect(importsOf(format, "context").node).toContain(`${join("context", "snapshot.js")}: node:crypto`);
  });
});
