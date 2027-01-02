/** Per-file read evidence: version ordinals of managed files only, never paths. */
import type { FileMetadata, SnapshotManifest } from "../context/types";
import { sha256Hex } from "./sha256";

export const FILES_READ_MAX = 32;
export const FILES_READ_PREFIX = "fi.skill.files_read.";
export const ORDINAL = "fi.skill.files_read.ordinal";
export const DROPPED = "fi.skill.files_read.dropped_count";
export const UNMANAGED = "fi.skill.files_read.unmanaged_count";
// Mirrors MAX_FILES in context/snapshot.ts (a test keeps them equal).
export const MAX_FILES = 1000;
const ZERO = BigInt(0);
const ONE = BigInt(1);

export interface FilesReadAttributes {
  readonly "fi.skill.files_read.ordinal"?: readonly number[];
  readonly "fi.skill.files_read.dropped_count"?: number;
  readonly "fi.skill.files_read.unmanaged_count"?: number;
}
/** newUnmanaged holds the unmanagedKey digests of the unmanaged paths new in the batch, never paths. */
export interface Built { readonly attrs: FilesReadAttributes; readonly keptBits: bigint; readonly newUnmanaged: ReadonlySet<string>; }
type Writable = { -readonly [K in keyof FilesReadAttributes]: FilesReadAttributes[K] };

export function codepointOrder(a: string, b: string): number {
  const left = Array.from(a, (char) => char.codePointAt(0)!);
  const right = Array.from(b, (char) => char.codePointAt(0)!);
  for (let i = 0; i < Math.min(left.length, right.length); i++)
    if (left[i] !== right[i]) return left[i] - right[i];
  return left.length - right.length;
}
export function manifestDigest(files: readonly FileMetadata[]): string {
  const pairs = [...files]
    .sort((a, b) => codepointOrder(a.path, b.path))
    .map((item) => [item.path, item.sha256]);
  // Match Python json.dumps(ensure_ascii=True), including UTF-16 surrogate pairs.
  const ascii = JSON.stringify(pairs).replace(
    /[\u007f-\uffff]/g,
    (char) => `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`,
  );
  return `sha256:${sha256Hex(surrogatePassBytes(ascii))}`;
}

// files_read is built only for a manifest that hashes to its identity digest.
// The result is cached only for a deeply frozen inventory (as the SDK builds it).
// A caller-owned manifest given to the public constructor is verified again on each
// read, so a later change to its file list cannot shift an ordinal under the digest.
const verified = new WeakMap<object, boolean>();
function immutableInventory(manifest: SnapshotManifest): boolean {
  return Object.isFrozen(manifest) && Object.isFrozen(manifest.identity) && Object.isFrozen(manifest.files)
    && manifest.files.every((file) => Object.isFrozen(file));
}
export function manifestVerified(manifest: SnapshotManifest): boolean {
  if (!immutableInventory(manifest)) return manifestDigest(manifest.files) === manifest.identity.digest;
  let ok = verified.get(manifest);
  if (ok === undefined) {
    ok = manifestDigest(manifest.files) === manifest.identity.digest;
    verified.set(manifest, ok);
  }
  return ok;
}
/** The version's paths in code-point order; ordinal = index. */
export function versionPaths(files: readonly { readonly path: string }[], mount = ""): string[] {
  return files.filter((file) => file.path.startsWith(mount)).map((file) => file.path.slice(mount.length)).sort(codepointOrder);
}
export function validOrdinals(ordinals: unknown, size: number): ordinals is readonly number[] {
  return Array.isArray(ordinals) && ordinals.length >= 1 && ordinals.length <= FILES_READ_MAX
    && ordinals.every((item) => Number.isSafeInteger(item) && item >= 0 && item < size)
    && new Set(ordinals).size === ordinals.length;
}
function validVersion(version: readonly unknown[]): version is readonly string[] {
  return version.length >= 1 && version.length <= MAX_FILES && version.every((path) => typeof path === "string")
    && version.every((path, i) => i === 0 || codepointOrder(version[i - 1] as string, path as string) < 0);
}
/** UTF-8 bytes of a path as Python path.encode("utf-8", "surrogatepass") gives them:
 * a lone surrogate is its 3-byte form, not U+FFFD, so distinct lone surrogates stay distinct. */
function surrogatePassBytes(path: string): Uint8Array {
  const bytes: number[] = [];
  for (const char of path) {
    const code = char.codePointAt(0)!;
    if (code < 0x80) bytes.push(code);
    else if (code < 0x800) bytes.push(0xc0 | (code >> 6), 0x80 | (code & 0x3f));
    else if (code < 0x10000) bytes.push(0xe0 | (code >> 12), 0x80 | ((code >> 6) & 0x3f), 0x80 | (code & 0x3f));
    else bytes.push(0xf0 | (code >> 18), 0x80 | ((code >> 12) & 0x3f), 0x80 | ((code >> 6) & 0x3f), 0x80 | (code & 0x3f));
  }
  return Uint8Array.from(bytes);
}
/** The stable digest kept in memory for an unmanaged path; the path is not kept.
 * Same value as Python's sha256 of path.encode("utf-8", "surrogatepass"). */
export function unmanagedKey(path: string): string {
  return sha256Hex(surrogatePassBytes(path));
}
/** One read batch -> Built, or undefined when nothing is new or the input is malformed.
 * unmanagedSeen holds the unmanagedKey digests already counted. */
export function filesReadAttrs(version: readonly string[], reads: readonly string[], recorded: bigint = ZERO,
  unmanagedSeen: ReadonlySet<string> = new Set<string>()): Built | undefined {
  if (!validVersion(version) || typeof recorded !== "bigint" || recorded < ZERO || !reads.every((path) => typeof path === "string")) return undefined;
  const index = new Map<string, number>(version.map((path, ordinal): [string, number] => [path, ordinal]));
  const entries: number[] = [];
  const unmanaged = new Set<string>();
  let batch = ZERO;
  for (const path of reads) {
    const ordinal = index.get(path);
    if (ordinal === undefined) {
      const digest = unmanagedKey(path);
      if (!unmanagedSeen.has(digest)) unmanaged.add(digest);
      continue;
    }
    const bit = ONE << BigInt(ordinal);
    if (((recorded | batch) & bit) !== ZERO) continue;
    batch |= bit;
    entries.push(ordinal);
  }
  const kept = entries.slice(0, FILES_READ_MAX);
  if (kept.length > 0 && !validOrdinals(kept, version.length)) return undefined;
  if (kept.length === 0 && unmanaged.size === 0) return undefined;
  const attrs: Writable = {};
  if (kept.length > 0) attrs[ORDINAL] = Object.freeze([...kept]);
  if (entries.length > kept.length) attrs[DROPPED] = entries.length - kept.length;
  if (unmanaged.size > 0) attrs[UNMANAGED] = unmanaged.size;
  let keptBits = ZERO;
  for (const ordinal of kept) keptBits |= ONE << BigInt(ordinal);
  return { attrs, keptBits, newUnmanaged: unmanaged };
}
/** Exact-name, per-key check: {} when absent, undefined when malformed, else the values to write. */
export function checkedFilesRead(input: Readonly<Record<string, unknown>>): FilesReadAttributes | undefined {
  const found = Object.entries(input).filter(([key]) => key.startsWith(FILES_READ_PREFIX));
  const result: Writable = {};
  for (const [key, value] of found) {
    if (key === ORDINAL) {
      if (!validOrdinals(value, MAX_FILES)) return undefined;
      result[ORDINAL] = Object.freeze([...value]);
    } else if (key === DROPPED || key === UNMANAGED) {
      if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 1) return undefined;
      result[key] = value;
    } else return undefined;
  }
  if (found.length === 0) return result;
  if (result[ORDINAL] === undefined && result[UNMANAGED] === undefined) return undefined;
  if (result[DROPPED] !== undefined && result[ORDINAL]?.length !== FILES_READ_MAX) return undefined;
  return result;
}
