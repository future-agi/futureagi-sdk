/** The digests are those of Node's crypto module, for every length around the 64-byte blocks. */
import { createHash } from "node:crypto";
import { manifestDigest as contextManifestDigest } from "../../context/snapshot";
import { manifestDigest, unmanagedKey } from "../../telemetry/files-read";
import { sha256Hex } from "../../telemetry/sha256";

const expected = (bytes: Uint8Array | string) => createHash("sha256").update(bytes).digest("hex");

/** The same bytes in every run. */
function bytesOf(length: number, seed: number): Uint8Array {
  let state = seed;
  return Uint8Array.from({ length }, () => {
    state = (Math.imul(state, 1103515245) + 12345) >>> 0;
    return state >>> 24;
  });
}

test("every length from 0 to 300 bytes, with several contents", () => {
  expect(sha256Hex(new Uint8Array(0))).toBe("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
  for (let length = 0; length <= 300; length++) {
    for (const bytes of [new Uint8Array(length), new Uint8Array(length).fill(0xff), bytesOf(length, length + 1), bytesOf(length, 7919 * length + 3)]) {
      expect(sha256Hex(bytes)).toBe(expected(bytes));
    }
  }
});

test.each([1000, 4095, 4096, 65_535, 65_536, 1_000_000, 1_048_576, 1_048_577])("%i bytes", (length) => {
  const bytes = bytesOf(length, length);
  expect(sha256Hex(bytes)).toBe(expected(bytes));
});

test("a part of a larger buffer, which is not changed", () => {
  const whole = bytesOf(500, 5);
  const before = Uint8Array.from(whole);
  expect(sha256Hex(whole.subarray(3, 131))).toBe(expected(whole.subarray(3, 131)));
  expect(whole).toEqual(before);
});

test("texts of every UTF-8 length", () => {
  const characters = ["a", "\u007f", "\u0080", "é", "\u07ff", "\u0800", "雪", "\uffff", "😀", "\u{10ffff}"];
  for (const character of characters) {
    for (const text of [character, `ref/${character}.md`, character.repeat(64), `${"x".repeat(55)}${character}`]) {
      expect(unmanagedKey(text)).toBe(expected(text));
    }
  }
  expect(unmanagedKey("")).toBe(expected(""));
});

test("the digest of an inventory is the one of the context module", () => {
  const files = ["SKILL.md", "ref/é.md", "ref/雪😀.md", 'a"\\\n\t\u007f.md'].map((path, i) => ({ path, sha256: String(i).repeat(64), sizeBytes: i }));
  expect(manifestDigest(files)).toBe(contextManifestDigest(files));
  expect(manifestDigest([])).toBe(contextManifestDigest([]));
});
