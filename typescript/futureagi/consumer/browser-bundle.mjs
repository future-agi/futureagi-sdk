// The platform client is also bundled for browsers and edge runtimes. Projects do that with the Node modules below marked
// external: the client loads them on demand, and only in Node. A module that is not in this list breaks their build, and
// one that is imported when the client loads breaks their page.
import { buildSync } from "esbuild";

const external = ["fs/promises", "http", "https", "net", "path", "tls", "zlib"].map((name) => `node:${name}`);
const esm = 'import { Client } from "@future-agi/sdk/platform"; globalThis.Client = Client;';
const commonjs = 'globalThis.Client = require("@future-agi/sdk/platform").Client;';

for (const [contents, options] of [
  [esm, { platform: "browser" }],
  [commonjs, { platform: "browser" }],
  // Without the "browser" maps of the packages.
  [esm, { platform: "neutral", mainFields: ["module", "main"] }],
]) {
  const { metafile } = buildSync({
    stdin: { contents, resolveDir: process.cwd() },
    bundle: true,
    format: "esm",
    external,
    metafile: true,
    write: false,
    outfile: "bundle.js",
    ...options,
  });
  const atLoad = metafile.outputs["bundle.js"].imports.filter(({ kind }) => kind === "import-statement");
  if (atLoad.length > 0) throw new Error(`the client imports ${atLoad.map(({ path }) => path)} when it loads`);
}
