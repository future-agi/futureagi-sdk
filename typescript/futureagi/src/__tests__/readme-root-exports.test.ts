// Every name the SDK's own READMEs and docs import from the package root (`from '@future-agi/sdk'`)
// must be exported by the root entry (OME-1684). The root entry `dist/*/index.{js,d.ts}` is compiled
// from src/index.ts, so the check resolves each documented name against src/index.ts with the
// TypeScript checker (values and types), and the value names also against the loaded module.
import fs from 'node:fs';
import path from 'node:path';
import ts from 'typescript';

import * as root from '../index';

const PKG = path.resolve(__dirname, '..', '..');
const REPO = path.resolve(PKG, '..', '..');
const ENTRY = path.join(PKG, 'src', 'index.ts');

function docFiles(): string[] {
  const out: string[] = [];
  const walk = (dir: string) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      if (entry.name === 'node_modules' || entry.name.startsWith('.') || entry.name === 'dist') continue;
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (/\.mdx?$/.test(entry.name) && !/CHANGELOG/i.test(entry.name)) out.push(full);
    }
  };
  walk(REPO);
  return out.sort();
}

const ROOT_IMPORT = /import\s+(type\s+)?\{([^}]*)\}\s*from\s*['"]@future-agi\/sdk['"]/g;

interface Documented {
  name: string;
  typeOnly: boolean;
  where: string;
}

function documentedRootImports(): Documented[] {
  const found: Documented[] = [];
  for (const file of docFiles()) {
    const text = fs.readFileSync(file, 'utf-8');
    for (const m of text.matchAll(ROOT_IMPORT)) {
      const clauseTypeOnly = Boolean(m[1]);
      const specifiers = m[2]
        .split('\n')
        .map((line) => line.replace(/\/\/.*$/, ''))
        .join(' ')
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean);
      for (const spec of specifiers) {
        const typeOnly = clauseTypeOnly || /^type\s+/.test(spec);
        const name = spec.replace(/^type\s+/, '').split(/\s+as\s+/)[0].trim();
        found.push({ name, typeOnly, where: path.relative(REPO, file) });
      }
    }
  }
  return found;
}

function rootExportNames(): Set<string> {
  const program = ts.createProgram([ENTRY], {
    target: ts.ScriptTarget.ES2020,
    module: ts.ModuleKind.CommonJS,
    moduleResolution: ts.ModuleResolutionKind.Node10,
    esModuleInterop: true,
    skipLibCheck: true,
    noEmit: true,
  });
  const checker = program.getTypeChecker();
  const source = program.getSourceFile(ENTRY);
  if (!source) throw new Error(`cannot load ${ENTRY}`);
  const moduleSymbol = checker.getSymbolAtLocation(source);
  if (!moduleSymbol) throw new Error(`no module symbol for ${ENTRY}`);
  return new Set(checker.getExportsOfModule(moduleSymbol).map((s) => s.getName()));
}

describe('README / docs root exports', () => {
  const documented = documentedRootImports();
  const exported = rootExportNames();

  test('the docs import names from the package root', () => {
    expect(documented.length).toBeGreaterThan(5);
    expect(documented.map((d) => d.name)).toEqual(expect.arrayContaining(['FutureAGIClient', 'Sandbox']));
  });

  test('every documented root import is exported from the package root', () => {
    const missing = documented.filter((d) => !exported.has(d.name)).map((d) => `${d.name} (${d.where})`);
    expect(missing).toEqual([]);
  });

  test('every documented value import resolves at runtime from the root module', () => {
    const rootModule = root as unknown as Record<string, unknown>;
    const missing = documented
      .filter((d) => !d.typeOnly && exported.has(d.name))
      .filter((d) => {
        // Type-only exports (interfaces/aliases) have no runtime value; only check names the checker sees as values.
        return rootModule[d.name] === undefined && !isTypeOnlyExport(d.name);
      })
      .map((d) => `${d.name} (${d.where})`);
    expect(missing).toEqual([]);
  });

  test('every sandbox module export is reachable from the root', () => {
    // QA (OME-1684) found sandbox types named in docs but missing from the root; keep every name the
    // sandbox module exports reachable from the package root too.
    const sandboxEntry = path.join(PKG, 'src', 'sandbox', 'index.ts');
    const program = ts.createProgram([sandboxEntry], { noEmit: true, skipLibCheck: true });
    const checker = program.getTypeChecker();
    const sym = checker.getSymbolAtLocation(program.getSourceFile(sandboxEntry)!)!;
    const sandboxExports = checker.getExportsOfModule(sym).map((s) => s.getName());
    expect(sandboxExports.filter((n) => !exported.has(n))).toEqual([]);
  });
});

let typeOnlyCache: Set<string> | undefined;
function isTypeOnlyExport(name: string): boolean {
  if (!typeOnlyCache) {
    const program = ts.createProgram([ENTRY], { noEmit: true, skipLibCheck: true, esModuleInterop: true });
    const checker = program.getTypeChecker();
    const sym = checker.getSymbolAtLocation(program.getSourceFile(ENTRY)!)!;
    typeOnlyCache = new Set(
      checker
        .getExportsOfModule(sym)
        .filter((s) => {
          const target = s.flags & ts.SymbolFlags.Alias ? checker.getAliasedSymbol(s) : s;
          return !(target.flags & ts.SymbolFlags.Value);
        })
        .map((s) => s.getName()),
    );
  }
  return typeOnlyCache.has(name);
}
