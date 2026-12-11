// Turn chosen TypeScript examples of the package README into consumer modules, so
// scripts/check-consumer.sh compiles them against the PACKED package the way a reader's project
// would. Each listed heading's first ```ts fence is written to its own .mts file, verbatim.
// A heading that is missing, or has no fence, fails the check.
//
//   node scripts/readme-examples.mjs <README.md> <out-dir>
import fs from 'node:fs';
import path from 'node:path';

const EXAMPLES = [
  ['### 2. Create, compile & run a prompt template', 'readme-prompt.mts'],
  ['## API overview', 'readme-api-overview.mts'],
];

const [readme, outDir] = process.argv.slice(2);
if (!readme || !outDir) {
  console.error('usage: node scripts/readme-examples.mjs <README.md> <out-dir>');
  process.exit(2);
}

const lines = fs.readFileSync(readme, 'utf-8').split('\n');
for (const [heading, file] of EXAMPLES) {
  const start = lines.indexOf(heading);
  if (start < 0) {
    console.error(`README heading not found: ${heading}`);
    process.exit(1);
  }
  let open = -1;
  let close = -1;
  for (let i = start + 1; i < lines.length; i++) {
    if (open < 0 && /^#{1,3} /.test(lines[i])) break; // next section, no fence
    if (open < 0 && /^```(ts|typescript)\s*$/.test(lines[i])) open = i;
    else if (open >= 0 && /^```\s*$/.test(lines[i])) {
      close = i;
      break;
    }
  }
  if (open < 0 || close < 0) {
    console.error(`no TypeScript fence under README heading: ${heading}`);
    process.exit(1);
  }
  fs.writeFileSync(path.join(outDir, file), `// Generated from "${heading}" of ${path.basename(readme)}.\n${lines.slice(open + 1, close).join('\n')}\n`);
}
console.log(`README examples: ${EXAMPLES.length} written to ${outDir}`);
