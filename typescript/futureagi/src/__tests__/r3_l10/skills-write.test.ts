import type { SnapshotSource } from "../../context/types";
import { Client } from "../../platform/client";
import {
  APIConnectionError,
  APIError,
  ConflictError,
  FutureAGIError,
  InternalServerError,
  PermissionDeniedError,
  RateLimitError,
  RedirectNotFollowedError,
  ResponseValidationError,
} from "../../platform/errors";
import type { Auth, FetchLike } from "../../platform/transport";
import {
  PartialLabelUpdateError,
  ProtectedLabelError,
  SkillMismatchError,
  SkillNotFoundError,
  SkillsClient,
  StaleReleaseRevisionError,
} from "../../skills";
import type { SkillFile } from "../../skills";
import { frontmatterName } from "../../skills/write";

// Skill writes at the real shared HTTP transport boundary: refusals, bodies, retries. Case names and row ids,
// fixtures and expected bodies match the Python suite (tests/r3_l10/test_skills_write.py; test function names without
// the "test_" prefix, rows in the same order). Python runs each case sync and async; TypeScript has one client.
//
// Python-only by design (JavaScript has no str subclasses or default query parameters):
// - local_validation_makes_no_request rows name-str-subclass, label-str-subclass, label-enum, label-note-str-subclass,
//   digest-str-subclass, evidence-str-subclass, tag-str-subclass, note-str-subclass, file-path-str-subclass and
//   file-content-str-subclass;
// - a_client_with_default_query_parameters_cannot_write and pre_read_sends_only_its_own_query;
// - a_client_with_its_own_http_auth_cannot_write (TypeScript has no httpx auth flow);
// - error_bodies_are_read_as_strict_json (TypeScript has no NaN-tolerant decoder);
// - the http-client-headers rows of a_default_idempotency_key_cannot_write (TypeScript has no injected HTTP client
//   headers).
// TypeScript-only by design (Python lists have no holes or inherited indexes): holed_builds_a_real_hole,
// inherited_builds_an_inherited_index and sparse_arrays_are_refused. Also TypeScript-only (httpx has no filtered
// browser responses): opaque_redirects_are_refused and opaque_redirect_after_the_first_label_is_a_known_partial_update.
// Python's ResponseValidationError carries data=None; TypeScript's has no data field, so that check is Python-only.

const SKILL_ID = "11111111-1111-4111-8111-111111111111";
const OTHER_ID = "22222222-2222-4222-8222-222222222222";
const EVIDENCE = "33333333-3333-4333-8333-333333333333";
const OLD_DIGEST = `sha256:${"a".repeat(64)}`;
const NEW_DIGEST = `sha256:${"b".repeat(64)}`;
const LIST = "/model-hub/skills/";
const PUBLISH = "/model-hub/skills/publish/";
const ORIGIN = "https://fixture.invalid";
const MOVED = `${ORIGIN}/model-hub/skills/moved/`; // same origin as the client
const MARKER = "Synthetic-Marker-7f3a";
const GET_LIST = `GET ${LIST}`;
const POST_PUBLISH = `POST ${PUBLISH}`;
// Non-ASCII characters are built from their code points so no source line holds them raw.
const SINGLE_RIGHT_ANGLE_QUOTE = String.fromCharCode(0x203a);
const BYTE_ORDER_MARK = String.fromCharCode(0xfeff);
const LINE_SEPARATOR = String.fromCharCode(0x2028);
const PARAGRAPH_SEPARATOR = String.fromCharCode(0x2029);
const NEXT_LINE = String.fromCharCode(0x85);
const NO_BREAK_SPACE = String.fromCharCode(0xa0);
const E_ACUTE = String.fromCharCode(0xe9);
const POINTER = `Protected labels move through a release request: open Skills ${SINGLE_RIGHT_ANGLE_QUOTE} Reviews in the app.`;
const PROTECTED =
  "are protected on this skill and can be moved only through a reviewed release request. No label was changed.";
const DEFAULT_LABELS: Record<string, number> = { production: 2, staging: 2 };

const put = (label: string, skillId: string = SKILL_ID): string => `PUT ${LIST}${skillId}/labels/${label}/`;
/** A deliberately wrong-typed input, for the local checks. */
const loose = (value: unknown): never => value as never;

type Json = Record<string, unknown>;

interface SkillOptions {
  name?: string;
  skillId?: string;
  revision?: number;
  protected?: string[];
  labels?: Record<string, number>;
  latest?: number | null;
}

/** The default skill: production protected, production and staging at 2, latest 2, revision 4. */
function skill(options: SkillOptions = {}): Json {
  return {
    id: options.skillId ?? SKILL_ID,
    name: options.name ?? "refund",
    description: "Use when refunding an order.",
    tags: [],
    release_revision: options.revision ?? 4,
    protected_label_names: [...(options.protected ?? ["production"])],
    labels: Object.entries(options.labels ?? DEFAULT_LABELS).map(([name, version]) => ({ name, version })),
    latest_version: options.latest === undefined ? 2 : options.latest,
    created_at: "2026-11-01T00:00:00Z",
    updated_at: "2026-11-01T00:00:00Z",
  };
}

interface PushOptions extends SkillOptions {
  unchanged?: boolean;
  digest?: string;
}

/** The default push result: version 3 (digest b...) created at revision 5. */
function pushed(number = 3, options: PushOptions = {}): Json {
  const revision = options.revision ?? 5;
  return {
    release_revision: revision,
    unchanged: options.unchanged ?? false,
    evidence: null,
    version: { number, digest: options.digest ?? NEW_DIGEST },
    skill: skill({ latest: number, ...options, revision }),
  };
}

function files(name = "refund"): SkillFile[] {
  return [{ path: "SKILL.md", content: `---\nname: ${name}\ndescription: Use when refunding.\n---\nSteps.\n` }];
}

/**
 * A scripted reply that builds a fresh response for each request (a response body can be read only once). Any other
 * scripted value is a result, sent in a 200 `{status: true, result}` envelope.
 */
class Answer {
  constructor(readonly build: () => Response) {}
}

const JSON_HEADERS = { "content-type": "application/json" };

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: JSON_HEADERS });
}

const ok = (result: unknown): Answer => new Answer(() => jsonResponse(200, { status: true, result }));

/** An error status with the backend's refusal envelope. */
const refusal = (status: number): Answer =>
  new Answer(() => jsonResponse(status, { status: false, code: "synthetic_refusal" }));

/** A redirect to a same-origin target that the writes must never request. */
const moved = (status: number): Answer =>
  new Answer(() => new Response(null, { status, headers: { location: MOVED } }));

/** A 200 envelope with the given `status` around a readable result. */
const envelope = (status: unknown, result: unknown): Answer => new Answer(() => jsonResponse(200, { status, result }));

/** A 200 JSON body sent exactly as written (so 5.0 stays 5.0 on the wire). */
const literal = (text: string): Answer =>
  new Answer(() => new Response(text, { status: 200, headers: JSON_HEADERS }));

const TIMEOUT = new Answer(() => {
  throw new TypeError("synthetic timeout");
});

const NOT_JSON = new Answer(
  () => new Response("<html>synthetic</html>", { status: 200, headers: { "content-type": "text/html" } }),
);

/**
 * What a browser fetch made with redirect "manual" returns for a redirect: a filtered response of type
 * "opaqueredirect" with status 0 (a Response cannot be constructed with status 0, so both are set on the instance).
 */
const OPAQUE_REDIRECT = new Answer(() => {
  const response = new Response(null, { status: 200 });
  Object.defineProperty(response, "type", { value: "opaqueredirect" });
  Object.defineProperty(response, "status", { value: 0 });
  return response;
});

function reply(value: unknown): Response {
  return (value instanceof Answer ? value : ok(value)).build();
}

interface Sent {
  method: string;
  path: string;
  url: string;
  query: URLSearchParams;
  headers: Headers;
  body: Json | null;
  raw: string | null;
  /** The fetch-level redirect mode the request was made with. */
  redirect: RequestInit["redirect"];
}

interface ServerSetup {
  pages?: unknown[][];
  /** List answers by page number (a page result, or an Answer); replaces `pages`. */
  listing?: unknown[];
  push?: unknown[];
  puts?: Record<string, unknown[]>;
  auth?: Auth;
}

/**
 * Records every request. Label writes answer with the next revision unless scripted. The client keeps its default
 * retries (2), so every "exactly one request" assertion proves the per-call override on writes.
 */
class Server {
  readonly requests: Sent[] = [];
  readonly platform: Client;
  private readonly pages: unknown[][];
  private readonly listing?: unknown[];
  private readonly push: unknown[];
  private readonly puts: Record<string, unknown[]>;

  constructor(setup: ServerSetup = {}) {
    this.pages = setup.pages ?? [[skill()]];
    this.listing = setup.listing;
    this.push = [...(setup.push ?? [pushed()])];
    this.puts = Object.fromEntries(Object.entries(setup.puts ?? {}).map(([label, replies]) => [label, [...replies]]));
    const fetch: FetchLike = async (input, init) => this.answer(input, init);
    this.platform = new Client({
      auth: setup.auth ?? { type: "api_key", apiKey: "synthetic-key", secretKey: "synthetic-secret" },
      baseUrl: ORIGIN,
      fetch,
    });
  }

  client(): SkillsClient {
    return new SkillsClient(this.platform);
  }

  calls(): string[] {
    return this.requests.map((request) => `${request.method} ${request.path}`);
  }

  bodies(method: string): Json[] {
    return this.requests.filter((request) => request.method === method).map((request) => request.body as Json);
  }

  private answer(input: string, init: RequestInit): Response {
    const url = new URL(input);
    const raw = typeof init.body === "string" ? init.body : null;
    const body = raw === null ? null : (JSON.parse(raw) as Json);
    const method = init.method ?? "GET";
    this.requests.push({
      method,
      path: url.pathname,
      url: url.toString(),
      query: url.searchParams,
      headers: new Headers(init.headers),
      body,
      raw,
      redirect: init.redirect,
    });
    if (method === "GET" && url.pathname === LIST) {
      const page = Number(url.searchParams.get("page"));
      if (this.listing !== undefined) return reply(this.listing[page - 1]);
      return reply({ results: this.pages[page - 1], total_pages: this.pages.length, page });
    }
    if (method === "POST" && url.pathname === PUBLISH) {
      if (!this.push.length) throw new Error("unexpected push");
      return reply(this.push.shift());
    }
    const match = /^\/model-hub\/skills\/([^/]+)\/labels\/([^/]+)\/$/.exec(url.pathname);
    if (method !== "PUT" || !match) throw new Error(`unexpected request ${method} ${url.pathname}`);
    const label = decodeURIComponent(match[2]);
    const scripted = this.puts[label];
    if (scripted?.length) return reply(scripted.shift());
    const sent = body ?? {};
    return reply({
      name: label,
      version: sent.version,
      version_id: "44444444-4444-4444-8444-444444444444",
      updated_at: "2026-11-02T00:00:00Z",
      release_revision: (sent.expected_release_revision as number) + 1,
    });
  }
}

type Call = (client: SkillsClient) => Promise<unknown>;
const SET = { version: 3, labels: ["canary"] };

/** The call Python's method-name tables make: the default arguments for each write. */
function callFor(method: string): Call {
  if (method === "create_version") return (c) => c.createVersion(files());
  if (method === "publish") return (c) => c.publish("refund", files(), { labels: ["canary"] });
  return (c) => c.setLabels("refund", SET);
}

/** The error `run` throws, or the value it returns. */
function thrown(run: () => unknown): unknown {
  try {
    return run();
  } catch (error) {
    return error;
  }
}

const BAD_INPUT: Array<[string, Call]> = [
  ["label-case", (c) => c.setLabels("refund", { version: 3, labels: ["Staging"] })],
  ["label-latest", (c) => c.setLabels("refund", { version: 3, labels: ["latest"] })],
  ["label-duplicate", (c) => c.setLabels("refund", { version: 3, labels: ["a", "a"] })],
  ["labels-21", (c) => c.setLabels("refund", { version: 3, labels: Array.from({ length: 21 }, (_, i) => `l${i}`) })],
  ["labels-empty", (c) => c.setLabels("refund", { version: 3, labels: [] })],
  ["labels-string", (c) => c.setLabels("refund", { version: 3, labels: loose("staging") })],
  ["version-0", (c) => c.setLabels("refund", { version: 0, labels: ["canary"] })],
  ["version-bool", (c) => c.setLabels("refund", { version: loose(true), labels: ["canary"] })],
  ["version-string", (c) => c.setLabels("refund", { version: loose("3"), labels: ["canary"] })],
  ["version-too-large", (c) => c.setLabels("refund", { version: 2 ** 53, labels: ["canary"] })],
  ["digest", (c) => c.setLabels("refund", { ...SET, expectedDigest: "sha256:abc" })],
  ["revision-negative", (c) => c.setLabels("refund", { ...SET, expectedReleaseRevision: -1 })],
  ["revision-bool", (c) => c.setLabels("refund", { ...SET, expectedReleaseRevision: loose(true) })],
  ["revision-too-large", (c) => c.setLabels("refund", { ...SET, expectedReleaseRevision: 2 ** 53 })],
  ["label-note-long", (c) => c.setLabels("refund", { ...SET, note: "x".repeat(501) })],
  ["label-note-none", (c) => c.setLabels("refund", { ...SET, note: loose(null) })],
  ["evidence", (c) => c.setLabels("refund", { ...SET, evidenceRunId: "run-1" })],
  ["evidence-braces", (c) => c.setLabels("refund", { ...SET, evidenceRunId: `{${EVIDENCE}}` })],
  ["evidence-urn", (c) => c.setLabels("refund", { ...SET, evidenceRunId: `urn:uuid:${EVIDENCE}` })],
  ["evidence-unhyphenated", (c) => c.setLabels("refund", { ...SET, evidenceRunId: EVIDENCE.replace(/-/g, "") })],
  ["name-syntax", (c) => c.setLabels("a:b", SET)],
  ["name-long", (c) => c.setLabels("r".repeat(65), SET)],
  ["files-empty", (c) => c.createVersion([])],
  ["file-no-content", (c) => c.createVersion(loose([{ path: "SKILL.md" }]))],
  ["file-extra-key", (c) => c.createVersion(loose([{ path: "SKILL.md", content: "x", mode: "644" }]))],
  ["file-path-empty", (c) => c.createVersion([{ path: "", content: "x" }])],
  ["file-path-repeated", (c) => c.createVersion([...files(), ...files()])],
  ["note-long", (c) => c.createVersion(files(), { note: "x".repeat(2001) })],
  ["note-none", (c) => c.createVersion(files(), { note: loose(null) })],
  ["tag", (c) => c.createVersion(files(), { tags: ["Bad Tag"] })],
  ["tags-21", (c) => c.createVersion(files(), { tags: Array.from({ length: 21 }, (_, i) => `t${i}`) })],
  ["tags-string", (c) => c.createVersion(files(), { tags: loose("billing") })],
  ["acknowledge", (c) => c.createVersion(files(), { acknowledgeWarnings: loose("yes") })],
  ["acknowledge-none", (c) => c.createVersion(files(), { acknowledgeWarnings: loose(null) })],
  ["publish-no-labels", (c) => c.publish("refund", files(), { labels: [] })],
  ["publish-other-name", (c) => c.publish("refund", files("other"), { labels: ["canary"] })],
  [
    "publish-repeated-name-key",
    (c) =>
      c.publish("refund", [{ path: "SKILL.md", content: "---\nname: refund\nname: other\n---\n" }], {
        labels: ["canary"],
      }),
  ],
  [
    "publish-no-frontmatter",
    (c) => c.publish("refund", [{ path: "SKILL.md", content: "name: refund\n" }], { labels: ["canary"] }),
  ],
  ["publish-no-skill-md", (c) => c.publish("refund", [{ path: "README.md", content: "x" }], { labels: ["canary"] })],
  ["publish-label-note", (c) => c.publish("refund", files(), { labels: ["canary"], labelNote: "x".repeat(501) })],
  ["publish-label-note-none", (c) => c.publish("refund", files(), { labels: ["canary"], labelNote: loose(null) })],
  ["publish-evidence", (c) => c.publish("refund", files(), { labels: ["canary"], evidenceRunId: "run-1" })],
  // Python's *-str-subclass and label-enum rows come here; they are Python-only (see the top of this file).
  [
    "publish-name-key-space-before-colon",
    (c) => c.publish("refund", [{ path: "SKILL.md", content: "---\nname : refund\n---\n" }], { labels: ["canary"] }),
  ],
  [
    "publish-name-value-nbsp",
    (c) =>
      c.publish("refund", [{ path: "SKILL.md", content: `---\nname:${NO_BREAK_SPACE}refund\n---\n` }], {
        labels: ["canary"],
      }),
  ],
  [
    "publish-empty-inline-then-indented-multiline-quote",
    (c) =>
      c.publish(
        "refund",
        [{ path: "SKILL.md", content: '---\ndescription:\n  "x\nname: refund\nother: y"\n---\n' }],
        { labels: ["canary"] },
      ),
  ],
];

test.each(BAD_INPUT)("local_validation_makes_no_request[%s]", async (_, call) => {
  const server = new Server();
  await expect(call(server.client())).rejects.toThrow(RangeError);
  expect(server.requests).toEqual([]);
});

// true: the frontmatter reads as naming exactly the skill "refund"; a string: it reads as that name; false: refused.
// A string content is the only SKILL.md; a list is the whole file set.
const FRONTMATTER: Array<[string, string | SkillFile[], boolean | string]> = [
  ["plain", "---\nname: refund\n---\n", true],
  ["crlf", "---\r\nname: refund\r\ndescription: x\r\n---\r\nBody\r\n", true],
  ["bare-cr", "---\rname: refund\rdescription: x\r---\r", true],
  ["bom", `${BYTE_ORDER_MARK}---\nname: refund\n---\n`, true],
  ["single-quoted", "---\nname: 'refund'  # the skill\n---\n", true],
  ["double-quoted", '---\nname: "refund"\n---\n', true],
  ["comment", "---\nname: refund # comment\n---\n", true],
  ["quoted-key", '---\n"name": refund\n---\n', true],
  ["fence-trailing-space", "--- \nname: refund\n---\t\n", true],
  ["blank-line-then-key", "---\nname: refund\n\ndescription: x\n---\n", true],
  ["comment-line-then-key", "---\nname: refund\n# note\ndescription: x\n---\n", true],
  ["block-scalar-other-key", "---\ndescription: |\n  name: other\nname: refund\n---\n", true],
  ["repeated-key", "---\nname: refund\nname: other\n---\n", false],
  ["repeated-key-crlf", "---\r\nname: refund\r\nname: other\r\n---\r\n", false],
  ["repeated-key-bare-cr", "---\nname: refund\rname: other\n---\n", false],
  ["repeated-quoted-key", '---\nname: refund\n"name": other\n---\n', false],
  ["repeated-single-quoted-key", "---\nname: refund\n'name': other\n---\n", false],
  ["nested-only", "---\nmeta:\n  name: refund\n---\n", false],
  ["no-name-key", "---\ndescription: x\n---\n", false],
  ["no-space", "---\nname:refund\n---\n", false],
  ["empty", "---\nname:\n---\n", false],
  ["flow-mapping", "---\n{name: refund}\n---\n", false],
  ["unclosed-quote", '---\nname: "refund\n---\n', false],
  ["quoted-value-spanning-lines", '---\nname: refund\ndescription: "x\n  y"\n---\n', false],
  // The first line below a key with no value on its line (indented, or a column-0 "- " item) holds that value: one
  // that starts with a tag or an anchor, or opens a quote or a flow collection it does not close on that line, may
  // span lines and hide later keys. One that closes on that line is read, unless it starts with a tag or an anchor
  // (refused even then: fail closed).
  ["empty-inline-then-indented-multiline-quote", '---\nname: refund\ndescription:\n  "abc\n  def"\n---\n', false],
  ["empty-inline-then-indented-single-quote", "---\nname: refund\ndescription:\n  'abc\n  def'\n---\n", false],
  ["empty-inline-then-indented-flow", "---\nname: refund\ndescription:\n  [a,\n  b]\n---\n", false],
  ["empty-inline-then-item-multiline-quote", '---\ndescription:\n- "x\nname: refund\nother: y"\n---\n', false],
  ["empty-inline-then-indented-tagged-quote", '---\nname: refund\ndescription:\n  !!str "abc\n  def"\n---\n', false],
  ["empty-inline-then-indented-anchored-quote", '---\nname: refund\ndescription:\n  &a "abc\n  def"\n---\n', false],
  ["empty-inline-then-closed-quoted-item", '---\nallowed-tools:\n  - "Read"\nname: refund\n---\n', true],
  ["empty-inline-then-closed-flow", "---\ntags:\n  [a, b]\nname: refund\n---\n", true],
  ["empty-inline-then-closed-quoted-value", '---\ndescription:\n  "One line."\nname: refund\n---\n', true],
  ["mapping-not-at-column-0", '---\n  description: "x\nname: refund\n\n  y"\n  name: other\n---\n', false],
  ["sequence-root", "---\n- name: refund\n---\n", false],
  ["no-frontmatter", "name: refund\n", false],
  ["unclosed-frontmatter", "---\nname: refund\n", false],
  ["leading-blank-line", "\n---\nname: refund\n---\n", false],
  ["name-continued", "---\nname: refund\n  other\n---\n", false],
  ["name-continued-after-blank", "---\nname: refund\n\n  other\n---\n", false],
  ["name-continued-after-comment", "---\nname: refund\n# note\n  other\n---\n", false],
  ["line-separator", `---\nname: refund\n# note${LINE_SEPARATOR}name: other\n---\n`, false],
  ["paragraph-separator", `---\nname: refund\n# note${PARAGRAPH_SEPARATOR}name: other\n---\n`, false],
  ["next-line", `---\nname: refund\n# note${NEXT_LINE}name: other\n---\n`, false],
  ["vertical-tab", "---\nname: refund\n# note\x0bname: other\n---\n", false],
  ["form-feed", "---\nname: refund\n# note\x0cname: other\n---\n", false],
  ["file-separator", "---\nname: refund\n# note\x1cname: other\n---\n", false],
  ["group-separator", "---\nname: refund\n# note\x1dname: other\n---\n", false],
  ["record-separator", "---\nname: refund\n# note\x1ename: other\n---\n", false],
  ["unit-separator-in-key", "---\nname\x1f: other\nname: refund\n---\n", false],
  ["quoted-key-no-space-after-colon", '---\n"name":refund\n---\n', false],
  ["plain-key-with-comment-marker", "---\ndescription #x: y\nname: refund\n---\n", false],
  ["explicit-key", "---\n? name\n: other\nname: refund\n---\n", false],
  ["tagged-key", "---\n!!str name: other\nname: refund\n---\n", false],
  ["anchor-key", "---\n&a name: other\nname: refund\n---\n", false],
  ["alias-key", "---\n*a : other\nname: refund\n---\n", false],
  ["flow-sequence-key", "---\n[name]: other\nname: refund\n---\n", false],
  ["escaped-double-quoted-key", '---\nname: refund\n"n\\x61me": other\n---\n', false],
  ["backslash-single-quoted-key", "---\nname: refund\n'n\\ame': other\n---\n", false],
  // The key is never trimmed: only exactly name, "name" or 'name' is the name key.
  ["key-leading-space-quoted", '---\n" name": refund\n---\n', false],
  ["key-trailing-space-quoted", '---\n"name ": refund\n---\n', false],
  ["key-space-before-colon", `---\nname${NO_BREAK_SPACE}: refund\n---\n`, false],
  // The colon follows name, "name" or 'name' immediately; only space and tab are YAML separation, and any whitespace
  // padding the name key or value is refused.
  ["ascii-space-before-colon", "---\nname : refund\n---\n", false],
  ["tab-before-colon", "---\nname\t: refund\n---\n", false],
  ["nbsp-before-colon", `---\nname${NO_BREAK_SPACE}: other\nname: refund\n---\n`, false],
  ["quoted-key-space-before-colon", '---\n"name" : refund\n---\n', false],
  ["single-quoted-key-tab-before-colon", "---\n'name'\t: refund\n---\n", false],
  ["nbsp-before-key", `---\n${NO_BREAK_SPACE}name: other\nname: refund\n---\n`, false],
  ["value-trailing-nbsp", `---\nname: refund${NO_BREAK_SPACE}\n---\n`, false],
  ["value-leading-nbsp", `---\nname: ${NO_BREAK_SPACE}refund\n---\n`, false],
  ["quoted-value-nbsp-before-comment", `---\nname: "refund"${NO_BREAK_SPACE}# x\n---\n`, false],
  ["other-key-space-before-colon", "---\ndescription : x\nname: refund\n---\n", true],
  ["name-null", "---\nname: null\n---\n", false],
  ["name-tilde", "---\nname: ~\n---\n", false],
  ["name-bool", "---\nname: true\n---\n", false],
  ["name-yes", "---\nname: yes\n---\n", false],
  ["name-number", "---\nname: 123\n---\n", false],
  ["name-hex", "---\nname: 0x1f\n---\n", false],
  ["name-exponent", "---\nname: 1e3\n---\n", false],
  ["name-negative-exponent", "---\nname: 1e-3\n---\n", false],
  ["name-octal", "---\nname: 0o17\n---\n", false],
  ["name-binary", "---\nname: 0b101\n---\n", false],
  ["name-hex-letters", "---\nname: 0xface\n---\n", false],
  ["name-leading-zero", "---\nname: 09\n---\n", false],
  // Only a complete non-string scalar is refused: these are plain names.
  ["name-0xford", "---\nname: 0xford\n---\n", "0xford"],
  ["name-123-456", "---\nname: 123-456\n---\n", "123-456"],
  ["name-quoted-null", '---\nname: "null"\n---\n', "null"],
  ["name-uppercase", "---\nname: Refund\n---\n", false],
  ["name-long", `---\nname: ${"r".repeat(65)}\n---\n`, false],
  // A long run of spaces is read in one pass (and the value is not a name).
  ["long-space-run", `---\nname: a${" ".repeat(60000)}b\n---\n`, false],
  // The block (opening through closing fence, LF-joined) is at most 65536 UTF-8 bytes.
  ["frontmatter-64-kib", `---\nname: refund\ndescription: ${"x".repeat(65502)}\n---\n`, true],
  ["frontmatter-over-64-kib", `---\nname: refund\ndescription: ${"x".repeat(65503)}\n---\n`, false],
  ["frontmatter-64-kib-utf8", `---\nname: refund\ndescription: ${E_ACUTE.repeat(32751)}\n---\n`, true],
  ["frontmatter-over-64-kib-utf8", `---\nname: refund\ndescription: ${E_ACUTE.repeat(32752)}\n---\n`, false],
  // Only the block counts: a short header before a large body is accepted.
  ["short-header-large-body", `---\nname: refund\n---\n${"x".repeat(4 * 1024 * 1024)}`, true],
  // The fence is checked first: a long first line that is not a fence is no frontmatter.
  ["no-frontmatter-long-first-line", "x".repeat(70000), false],
  // A list is the whole file set rather than the SKILL.md content.
  [
    "two-skill-md",
    [
      { path: "SKILL.md", content: "---\nname: refund\n---\n" },
      { path: "SKILL.md", content: "---\nname: refund\n---\n" },
    ],
    false,
  ],
];

test.each(FRONTMATTER)("frontmatter_name_fails_closed[%s]", (_, content, accepted) => {
  // accepted: true reads as "refund", a string reads as that name, false is refused.
  const given = typeof content === "string" ? [{ path: "SKILL.md", content }] : content;
  if (accepted) {
    expect(frontmatterName(given)).toBe(accepted === true ? "refund" : accepted);
  } else {
    expect(() => frontmatterName(given)).toThrow(RangeError);
  }
});

test("frontmatter_over_64_kib_says_so", () => {
  const content = `---\nname: refund\ndescription: ${"x".repeat(65503)}\n---\n`;
  const error = thrown(() => frontmatterName([{ path: "SKILL.md", content }]));
  expect(error).toBeInstanceOf(RangeError);
  expect((error as Error).message).toBe("SKILL.md frontmatter is larger than 64 KiB");
});

test("unterminated_frontmatter_over_64_kib_says_so", () => {
  // Reading stops at the limit: without a closing fence the block is still too large, not merely unterminated.
  const content = `---\nname: refund\n${"x\n".repeat(2 * 1024 * 1024)}`;
  const error = thrown(() => frontmatterName([{ path: "SKILL.md", content }]));
  expect(error).toBeInstanceOf(RangeError);
  expect((error as Error).message).toBe("SKILL.md frontmatter is larger than 64 KiB");
});

test("no_frontmatter_long_first_line_says_so", () => {
  // A file with no frontmatter is unreadable, however long its first line is.
  const error = thrown(() => frontmatterName([{ path: "SKILL.md", content: "x".repeat(70000) }]));
  expect(error).toBeInstanceOf(RangeError);
  expect((error as Error).message).toBe(
    "SKILL.md must start with a '---' frontmatter block that has exactly one top-level 'name' key equal to the skill name",
  );
});

test("create_version_pushes_without_labels", async () => {
  const server = new Server();
  const result = await server.client().createVersion(files());
  expect(server.calls()).toEqual([POST_PUBLISH]);
  const [body] = server.bodies("POST");
  expect(body).toEqual({ files: files(), note: "", labels: [], acknowledge_warnings: false });
  expect(Object.keys(body)).toEqual(["files", "note", "labels", "acknowledge_warnings"]);
  const headers = server.requests[0].headers;
  expect(headers.get("x-api-key")).toBe("synthetic-key");
  expect(headers.has("idempotency-key")).toBe(false);
  expect(result).toEqual({
    skillId: SKILL_ID,
    name: "refund",
    number: 3,
    digest: NEW_DIGEST,
    unchanged: false,
    releaseRevision: 5,
  });
});

test("create_version_sends_optional_fields_in_order", async () => {
  const server = new Server();
  await server.client().createVersion(files(), {
    note: "synthetic",
    tags: ["billing"],
    acknowledgeWarnings: true,
    expectedDigest: OLD_DIGEST,
    evidenceRunId: EVIDENCE,
  });
  const [body] = server.bodies("POST");
  expect(body).toEqual({
    files: files(),
    note: "synthetic",
    labels: [],
    acknowledge_warnings: true,
    tags: ["billing"],
    expected_digest: OLD_DIGEST,
    evidence_run_id: EVIDENCE,
  });
  expect(Object.keys(body)).toEqual([
    "files",
    "note",
    "labels",
    "acknowledge_warnings",
    "tags",
    "expected_digest",
    "evidence_run_id",
  ]);
});

/** A deep copy of `data` with `path` set to `value`, or removed when no value is given. */
function edit(path: string[], ...value: [unknown?]): (data: unknown) => unknown {
  return (data) => {
    const copy = JSON.parse(JSON.stringify(data)) as Json;
    let target = copy;
    for (const key of path.slice(0, -1)) target = target[key] as Json;
    const last = path[path.length - 1];
    if (value.length === 0) delete target[last];
    else target[last] = value[0];
    return copy;
  };
}

test("create_version_checks_only_the_push_fields", async () => {
  const result = edit(["skill", "labels"], null)(edit(["skill", "protected_label_names"], null)(pushed()));
  const server = new Server({ push: [result] });
  const version = await server.client().createVersion(files());
  expect(version.number).toBe(3);
  expect(version.skillId).toBe(SKILL_ID);
  expect(server.calls()).toEqual([POST_PUBLISH]);
});

const MALFORMED_PUSH: Array<[string, (data: unknown) => unknown]> = [
  ["not-object", () => ["not", "an", "object"]],
  ["revision-missing", edit(["release_revision"])],
  ["revision-string", edit(["release_revision"], "5")],
  ["revision-bool", edit(["release_revision"], true)],
  ["revision-negative", edit(["release_revision"], -1)],
  ["unchanged-missing", edit(["unchanged"])],
  ["unchanged-string", edit(["unchanged"], "false")],
  ["version-missing", edit(["version"])],
  ["number-string", edit(["version", "number"], "3")],
  ["number-bool", edit(["version", "number"], true)],
  ["number-zero", edit(["version", "number"], 0)],
  ["digest-missing", edit(["version", "digest"])],
  ["digest-malformed", edit(["version", "digest"], "sha256:xyz")],
  ["skill-missing", edit(["skill"])],
  ["skill-id-missing", edit(["skill", "id"])],
  ["skill-id-not-uuid", edit(["skill", "id"], "not-a-uuid")],
  ["skill-id-path", edit(["skill", "id"], `../${SKILL_ID}`)],
  ["skill-name-empty", edit(["skill", "name"], "")],
  ["skill-name-malformed", edit(["skill", "name"], `refund\n${MARKER}`)],
  ["revision-fraction", edit(["release_revision"], 5.5)],
  ["number-unsafe", edit(["version", "number"], 2 ** 53)],
  ["failure-envelope", (result) => envelope(false, result)],
  ["status-string", (result) => envelope("true", result)],
];

test.each(MALFORMED_PUSH)("malformed_push_result_fails_closed[%s]", async (_, mutate) => {
  const server = new Server({ push: [mutate(pushed())] });
  await expect(server.client().createVersion(files())).rejects.toThrow(ResponseValidationError);
  expect(server.calls()).toEqual([POST_PUBLISH]);
});

const MALFORMED_PUSHED_STATE: Array<[string, (data: unknown) => unknown]> = [
  ["protected-missing", edit(["skill", "protected_label_names"])],
  ["labels-null", edit(["skill", "labels"], null)],
  ["latest-string", edit(["skill", "latest_version"], "3")],
  // An otherwise valid push result in an envelope whose status is the number 1, not true.
  ["status-one", (result) => envelope(1, result)],
];

test.each(MALFORMED_PUSHED_STATE)("publish_checks_the_pushed_skill_state[%s]", async (_, mutate) => {
  const server = new Server({ push: [mutate(pushed())] });
  await expect(server.client().publish("refund", files(), { labels: ["canary"] })).rejects.toThrow(
    ResponseValidationError,
  );
  expect(server.calls()).toEqual([GET_LIST, POST_PUBLISH]);
});

type ErrorClass = typeof APIError | typeof APIConnectionError | typeof ResponseValidationError;

const ONCE: Array<[string, string, Answer, ErrorClass, string[]]> = [
  ["create-version-post-429", "create_version", refusal(429), RateLimitError, [POST_PUBLISH]],
  ["publish-post-429", "publish", refusal(429), RateLimitError, [GET_LIST, POST_PUBLISH]],
  ["set-labels-put-503", "set_labels", refusal(503), InternalServerError, [GET_LIST, put("canary")]],
  ["set-labels-put-429", "set_labels", refusal(429), RateLimitError, [GET_LIST, put("canary")]],
  ["set-labels-put-timeout", "set_labels", TIMEOUT, APIConnectionError, [GET_LIST, put("canary")]],
  ["publish-put-503", "publish", refusal(503), InternalServerError, [GET_LIST, POST_PUBLISH, put("canary")]],
];

test.each(ONCE)("writes_are_sent_once_with_client_retries_on[%s]", async (_, method, answer, error, expected) => {
  const replies = [answer, answer, answer];
  const server =
    expected[expected.length - 1] === POST_PUBLISH ? new Server({ push: replies }) : new Server({ puts: { canary: replies } });
  await expect(callFor(method)(server.client())).rejects.toThrow(error);
  expect(server.calls()).toEqual(expected);
});

// A same-origin Location is not followed either: the 3xx is the answer.
const REDIRECTS: Array<[string, string, () => Server, number, string[]]> = [
  ["create-version-post-307", "create_version", () => new Server({ push: [moved(307)] }), 307, [POST_PUBLISH]],
  ["create-version-post-308", "create_version", () => new Server({ push: [moved(308)] }), 308, [POST_PUBLISH]],
  ["publish-post-307", "publish", () => new Server({ push: [moved(307)] }), 307, [GET_LIST, POST_PUBLISH]],
  ["publish-post-308", "publish", () => new Server({ push: [moved(308)] }), 308, [GET_LIST, POST_PUBLISH]],
  ["list-get-307", "set_labels", () => new Server({ listing: [moved(307)] }), 307, [GET_LIST]],
  [
    "put-1-308",
    "set_labels",
    () => new Server({ puts: { canary: [moved(308)] } }),
    308,
    [GET_LIST, put("canary")],
  ],
];

test.each(REDIRECTS)("write_path_redirects_are_not_followed[%s]", async (_, method, build, status, expected) => {
  const server = build();
  const error = await callFor(method)(server.client()).catch((e: unknown) => e);
  expect((error as Error).constructor).toBe(APIError);
  expect(error).toMatchObject({ status });
  expect(server.calls()).toEqual(expected);
  // fetch itself is told not to follow (GET, POST and PUT alike); the SDK then decides not to either.
  expect(server.requests.map((request) => request.redirect)).toEqual(expected.map(() => "manual"));
});

// TypeScript only: a redirect a browser hides is refused as a redirect (no numeric status), never decoded as a result
// and never retried.
const OPAQUE: Array<[string, string, () => Server, string[]]> = [
  ["create-version-post", "create_version", () => new Server({ push: [OPAQUE_REDIRECT] }), [POST_PUBLISH]],
  ["publish-post", "publish", () => new Server({ push: [OPAQUE_REDIRECT] }), [GET_LIST, POST_PUBLISH]],
  ["list-get", "set_labels", () => new Server({ listing: [OPAQUE_REDIRECT] }), [GET_LIST]],
  ["put-1", "set_labels", () => new Server({ puts: { canary: [OPAQUE_REDIRECT] } }), [GET_LIST, put("canary")]],
];

test.each(OPAQUE)("opaque_redirects_are_refused[%s]", async (_, method, build, expected) => {
  const server = build();
  const error = await callFor(method)(server.client()).catch((e: unknown) => e);
  expect((error as Error).constructor).toBe(RedirectNotFollowedError);
  expect((error as Error).message).toBe("A redirect answer was not followed.");
  expect(error).not.toHaveProperty("status");
  expect(server.calls()).toEqual(expected);
  expect(server.requests.map((request) => request.redirect)).toEqual(expected.map(() => "manual"));
});

test("opaque_redirect_after_the_first_label_is_a_known_partial_update", async () => {
  const server = new Server({ puts: { canary: [OPAQUE_REDIRECT] } });
  const error = await server
    .client()
    .setLabels("refund", { version: 3, labels: ["staging", "canary", "beta"] })
    .catch((e: unknown) => e);
  expect(error).toBeInstanceOf(PartialLabelUpdateError);
  expect(error).toMatchObject({ applied: ["staging"], failedLabel: "canary", releaseRevision: 5, outcomeUnknown: false });
  expect(((error as PartialLabelUpdateError).cause as Error).constructor).toBe(RedirectNotFollowedError);
  expect(server.calls()).toEqual([GET_LIST, put("staging"), put("canary")]);
});

// Python's ids; TypeScript has no keyword arguments, so an undeclared key in the params object throws RangeError.
const UNSUPPORTED: Array<[string, Call]> = [
  ["create-version-extra-body", (c) => c.createVersion(files(), loose({ extraBody: { labels: ["production"] } }))],
  ["set-labels-max-retries", (c) => c.setLabels("refund", loose({ ...SET, maxRetries: 3 }))],
  ["publish-options", (c) => c.publish("refund", files(), loose({ labels: ["canary"], options: null }))],
  ["publish-extra-query", (c) => c.publish("refund", files(), loose({ labels: ["canary"], extraQuery: { page: 2 } }))],
];

test.each(UNSUPPORTED)("unsupported_keyword_arguments_raise_type_error[%s]", async (_, call) => {
  const server = new Server();
  await expect(call(server.client())).rejects.toThrow(RangeError);
  expect(server.requests).toEqual([]);
});

test("set_labels_chains_the_returned_revision", async () => {
  // PUT 1 answers 9, not 4 + 1: PUT 2 must send exactly 9, and the result carries PUT 2's 12.
  const server = new Server({
    puts: {
      staging: [{ name: "staging", version: 3, release_revision: 9 }],
      canary: [{ name: "canary", version: 3, release_revision: 12 }],
    },
  });
  const result = await server.client().setLabels("refund", { version: 3, labels: ["staging", "canary"] });
  expect(server.bodies("PUT").map((body) => body.expected_release_revision)).toEqual([4, 9]);
  expect(result.releaseRevision).toBe(12);
  expect(server.calls()).toEqual([GET_LIST, put("staging"), put("canary")]);
  // canary has no pointer yet: its expected_version goes on the wire as a literal null.
  expect(server.requests[2].raw).toContain('"expected_version":null');
});

test("set_labels_chains_the_release_revision", async () => {
  const server = new Server();
  const result = await server.client().setLabels("refund", {
    version: 3,
    labels: ["staging", "canary"],
    expectedReleaseRevision: 4,
    expectedDigest: OLD_DIGEST,
    note: "ship it",
    evidenceRunId: EVIDENCE,
  });
  expect(server.calls()).toEqual([GET_LIST, put("staging"), put("canary")]);
  expect([...server.requests[0].query.entries()]).toEqual([
    ["search", "refund"],
    ["sort", "name"],
    ["page_size", "100"],
    ["page", "1"],
  ]);
  const common = { version: 3, expected_digest: OLD_DIGEST, note: "ship it", evidence_run_id: EVIDENCE };
  const bodies = server.bodies("PUT");
  expect(bodies).toEqual([
    { ...common, expected_release_revision: 4, expected_version: 2 },
    // An unassigned label is sent with an explicit null: it must not exist yet.
    { ...common, expected_release_revision: 5, expected_version: null },
  ]);
  expect(Object.keys(bodies[1])).toEqual([
    "version",
    "expected_release_revision",
    "expected_version",
    "expected_digest",
    "note",
    "evidence_run_id",
  ]);
  expect(server.requests[2].raw).toContain('"expected_version":null');
  expect(server.requests.every((request) => !request.headers.has("idempotency-key"))).toBe(true);
  expect(result).toEqual({
    skillId: SKILL_ID,
    version: 3,
    applied: ["staging", "canary"],
    unchanged: [],
    releaseRevision: 6,
  });
});

test("protected_label_is_refused_before_any_write", async () => {
  const server = new Server();
  const error = await server
    .client()
    .setLabels("refund", { version: 3, labels: ["canary", "production"] })
    .catch((e: unknown) => e);
  expect(error).toBeInstanceOf(ProtectedLabelError);
  expect(error).toMatchObject({ skillId: SKILL_ID, labels: ["production"], releaseRevision: 4, version: null });
  expect((error as Error).message).toBe(`Label(s) 'production' ${PROTECTED} ${POINTER}`);
  expect(server.calls()).toEqual([GET_LIST]);
});

const PROTECTION: Array<[string, string[], string, boolean]> = [
  ["stable-refused", ["stable"], "stable", true],
  ["stable-lets-production-through", ["stable"], "production", false],
  ["production-refused", ["production"], "production", true],
];

test.each(PROTECTION)("protection_comes_from_the_skill_data[%s]", async (_, protectedNames, label, refused) => {
  const server = new Server({ pages: [[skill({ protected: protectedNames })]] });
  const run = server.client().setLabels("refund", { version: 3, labels: [label] });
  if (refused) {
    await expect(run).rejects.toThrow(ProtectedLabelError);
    expect(server.calls()).toEqual([GET_LIST]);
  } else {
    const result = await run;
    expect(result.applied).toEqual([label]);
    expect(server.calls()).toEqual([GET_LIST, put(label)]);
  }
});

const MALFORMED_STATE: Array<[string, (data: unknown) => unknown]> = [
  ["protected-null", edit(["protected_label_names"], null)],
  ["protected-missing", edit(["protected_label_names"])],
  ["protected-holds-null", edit(["protected_label_names"], ["production", null])],
  ["protected-holds-empty", edit(["protected_label_names"], ["production", ""])],
  ["labels-null", edit(["labels"], null)],
  ["labels-missing", edit(["labels"])],
  ["label-null", edit(["labels"], [null])],
  ["label-name-null", edit(["labels"], [{ name: null, version: 2 }])],
  ["label-name-empty", edit(["labels"], [{ name: "", version: 2 }])],
  ["label-version-null", edit(["labels"], [{ name: "staging", version: null }])],
  ["label-version-string", edit(["labels"], [{ name: "staging", version: "2" }])],
  ["label-version-bool", edit(["labels"], [{ name: "staging", version: true }])],
  [
    "label-repeated",
    edit(
      ["labels"],
      [
        { name: "staging", version: 2 },
        { name: "staging", version: 1 },
      ],
    ),
  ],
  ["revision-null", edit(["release_revision"], null)],
  ["revision-missing", edit(["release_revision"])],
  ["revision-string", edit(["release_revision"], "4")],
  ["revision-bool", edit(["release_revision"], true)],
  ["latest-string", edit(["latest_version"], "2")],
  ["latest-zero", edit(["latest_version"], 0)],
  ["latest-bool", edit(["latest_version"], true)],
  ["latest-missing", edit(["latest_version"])],
  ["id-not-uuid", edit(["id"], "not-a-uuid")],
  ["id-path", edit(["id"], `${SKILL_ID}/`)],
  ["revision-fraction", edit(["release_revision"], 4.5)],
  ["latest-unsafe", edit(["latest_version"], 2 ** 53)],
];

test.each(MALFORMED_STATE)("malformed_skill_state_fails_closed[%s]", async (_, mutate) => {
  const server = new Server({ pages: [[mutate(skill())]] });
  await expect(server.client().setLabels("refund", SET)).rejects.toThrow(ResponseValidationError);
  expect(server.calls()).toEqual([GET_LIST]);
});

test("label_already_at_the_version_is_unchanged", async () => {
  const server = new Server({ pages: [[skill({ labels: { production: 3, staging: 3 } })]] });
  const result = await server
    .client()
    .setLabels("refund", { version: 3, labels: ["production", "staging", "canary"] });
  expect(result.unchanged).toEqual(["production", "staging"]);
  expect(result.applied).toEqual(["canary"]);
  expect(server.calls()).toEqual([GET_LIST, put("canary")]);
  expect(server.bodies("PUT")).toEqual([{ version: 3, expected_release_revision: 4, expected_version: null }]);
});

test("name_lookup_picks_the_exact_name_across_pages", async () => {
  const server = new Server({ pages: [[skill({ name: "refund-v2", skillId: OTHER_ID })], [skill()]] });
  const result = await server.client().setLabels("refund", SET);
  expect(result.skillId).toBe(SKILL_ID);
  expect(server.calls()).toEqual([GET_LIST, GET_LIST, put("canary")]);
  expect(server.requests.slice(0, 2).map((request) => request.query.get("page"))).toEqual(["1", "2"]);
});

const LOOKUP: Array<[string, unknown[][], number, string]> = [
  ["none", [[skill({ name: "refund-v2", skillId: OTHER_ID })]], 0, "No skill is named 'refund'. Nothing was written."],
  ["two", [[skill()], [skill({ skillId: OTHER_ID })]], 2, "2 skills are named 'refund'. Nothing was written."],
];

test.each(LOOKUP)("name_lookup_needs_exactly_one_match[%s]", async (_, pages, matches, message) => {
  const server = new Server({ pages });
  const error = await server.client().setLabels("refund", SET).catch((e: unknown) => e);
  expect(error).toBeInstanceOf(SkillNotFoundError);
  expect(error).toMatchObject({ skillName: "refund", matches, message });
  expect(server.requests.every((request) => request.method === "GET")).toBe(true);
});

// Valid pages: one holding the skill, and one for a name no skill has. Each row below changes one field of one of
// them (the whole page for page-not-object) and names the check that refuses it.
const VALID_PAGE = { results: [skill()], total_pages: 1, page: 1 };
const VALID_EMPTY_PAGE = { results: [], total_pages: 0, page: 1 };
const NO_TOTAL = "skill list page has no valid total_pages";
const NO_PAGE = "skill list page has no valid page number";
const NO_ITEM_NAME = "skill list item has no name";
const LIST_FAILURE = "skill list answered with a failure status";

const MALFORMED_LIST: Array<[string, unknown, string]> = [
  ["page-not-object", ["not", "a", "page"], "skill list page is not an object"],
  ["results-missing", edit(["results"])(VALID_PAGE), "skill list page has no results list"],
  ["results-not-list", edit(["results"], {})(VALID_PAGE), "skill list page has no results list"],
  ["total-pages-missing", edit(["total_pages"])(VALID_PAGE), NO_TOTAL],
  ["total-pages-string", edit(["total_pages"], "1")(VALID_PAGE), NO_TOTAL],
  ["total-pages-bool", edit(["total_pages"], true)(VALID_PAGE), NO_TOTAL],
  ["total-pages-negative", edit(["total_pages"], -1)(VALID_PAGE), NO_TOTAL],
  ["page-past-total", edit(["total_pages"], 0)(VALID_PAGE), "skill list page is past total_pages"],
  ["empty-page-before-total", edit(["total_pages"], 2)(VALID_EMPTY_PAGE), "skill list page is empty before total_pages"],
  ["item-not-object", edit(["results"], [["refund"]])(VALID_PAGE), NO_ITEM_NAME],
  ["item-name-missing", edit(["results", "0", "name"])(VALID_PAGE), NO_ITEM_NAME],
  ["page-missing", edit(["page"])(VALID_PAGE), NO_PAGE],
  ["page-string", edit(["page"], "1")(VALID_PAGE), NO_PAGE],
  ["page-bool", edit(["page"], true)(VALID_PAGE), NO_PAGE],
  ["page-misnumbered", edit(["page"], 2)(VALID_PAGE), "skills list returned page 2 for page 1"],
  ["failure-envelope", envelope(false, VALID_PAGE), LIST_FAILURE],
  ["status-null", envelope(null, VALID_PAGE), LIST_FAILURE],
];

test.each(MALFORMED_LIST)("malformed_list_fails_closed[%s]", async (_, page, diagnostic) => {
  // Never read as "no skill": publish would then push to a skill it did not check.
  const server = new Server({ listing: [page] });
  const error = await server
    .client()
    .publish("refund", files(), { labels: ["canary"] })
    .catch((e: unknown) => e);
  expect((error as Error).constructor).toBe(ResponseValidationError);
  expect((error as Error).message).toBe(diagnostic);
  expect(server.calls()).toEqual([GET_LIST]);
});

test("repeated_list_page_fails_closed", async () => {
  // Page 2 answered with page 1 again: never read as "no skill named refund".
  const first = { results: [skill({ name: "refund-v2", skillId: OTHER_ID })], total_pages: 2, page: 1 };
  const server = new Server({ listing: [first, first] });
  const error = await server
    .client()
    .publish("refund", files(), { labels: ["canary"] })
    .catch((e: unknown) => e);
  expect(error).toBeInstanceOf(ResponseValidationError);
  expect((error as Error).message.endsWith("skills list returned page 1 for page 2")).toBe(true);
  expect(server.calls()).toEqual([GET_LIST, GET_LIST]);
});

const STALE: Array<[string, Call]> = [
  ["set-labels", (c) => c.setLabels("refund", { ...SET, expectedReleaseRevision: 3 })],
  ["publish", (c) => c.publish("refund", files(), { labels: ["canary"], expectedReleaseRevision: 3 })],
];

test.each(STALE)("stale_release_revision_writes_nothing[%s]", async (_, call) => {
  const server = new Server();
  const error = await call(server.client()).catch((e: unknown) => e);
  expect(error).toBeInstanceOf(StaleReleaseRevisionError);
  expect(error).toMatchObject({ expected: 3, current: 4 });
  expect(server.calls()).toEqual([GET_LIST]);
});

const FIRST_FAILURES: Array<[string, unknown, ErrorClass]> = [
  ["conflict-409", refusal(409), ConflictError],
  ["timeout", TIMEOUT, APIConnectionError],
  ["non-json-200", NOT_JSON, APIError],
  ["malformed", { name: "staging", version: 3, release_revision: true }, ResponseValidationError],
  ["echo-other-label", { name: "canary", version: 3, release_revision: 5 }, ResponseValidationError],
  [
    "failure-envelope",
    envelope(false, { name: "staging", version: 3, release_revision: 5 }),
    ResponseValidationError,
  ],
];

test.each(FIRST_FAILURES)("first_label_failure_passes_through[%s]", async (_, answer, cls) => {
  const server = new Server({ puts: { staging: [answer, answer, answer] } });
  const error = await server
    .client()
    .setLabels("refund", { version: 3, labels: ["staging", "canary"] })
    .catch((e: unknown) => e);
  expect(error).toBeInstanceOf(cls);
  expect(error).not.toBeInstanceOf(PartialLabelUpdateError);
  expect(server.calls()).toEqual([GET_LIST, put("staging")]);
});

const LATER_FAILURES: Array<[string, unknown, ErrorClass, number | null, boolean]> = [
  ["conflict-409", refusal(409), ConflictError, 409, false],
  ["redirect-307", refusal(307), APIError, 307, false],
  ["redirect-307-location", moved(307), APIError, 307, false],
  ["redirect-308-location", moved(308), APIError, 308, false],
  ["rate-limit-429", refusal(429), RateLimitError, 429, false],
  ["server-500", refusal(500), InternalServerError, 500, true],
  ["gateway-504", refusal(504), InternalServerError, 504, true],
  ["non-json-200", NOT_JSON, APIError, 200, true],
  // NaN is not JSON: the body is unreadable, as in Python, not a malformed result.
  [
    "nan-token",
    literal('{"status": true, "result": {"name": "canary", "version": 3, "release_revision": NaN}}'),
    APIError,
    200,
    true,
  ],
  ["timeout", TIMEOUT, APIConnectionError, null, true],
  ["malformed", { name: "canary", version: 3, release_revision: "6" }, ResponseValidationError, null, true],
  ["echo-other-label", { name: "staging", version: 3, release_revision: 6 }, ResponseValidationError, null, true],
  ["echo-other-version", { name: "canary", version: 4, release_revision: 6 }, ResponseValidationError, null, true],
  // A failure status beside a readable result: the write may have happened.
  [
    "failure-envelope",
    envelope(false, { name: "canary", version: 3, release_revision: 6 }),
    ResponseValidationError,
    null,
    true,
  ],
];

test.each(LATER_FAILURES)(
  "failure_after_the_first_label_is_a_partial_update[%s]",
  async (_, answer, cls, status, outcomeUnknown) => {
    const server = new Server({ puts: { canary: [answer, answer, answer] } });
    const error = await server
      .client()
      .setLabels("refund", { version: 3, labels: ["staging", "canary", "beta"] })
      .catch((e: unknown) => e);
    expect(error).toBeInstanceOf(PartialLabelUpdateError);
    expect(error).toMatchObject({
      skillId: SKILL_ID,
      version: 3,
      applied: ["staging"],
      failedLabel: "canary",
      releaseRevision: 5,
      outcomeUnknown,
    });
    const cause = (error as PartialLabelUpdateError).cause;
    expect((cause as Error).constructor).toBe(cls);
    if (status !== null) expect(cause).toMatchObject({ status });
    expect((error as Error).message).toBe(
      outcomeUnknown
        ? "The outcome of moving label 'canary' is unknown; labels already moved: 'staging'. Read the skill before retrying."
        : "Moving label 'canary' failed; labels already moved: 'staging'. Later labels were not tried.",
    );
    expect(server.calls()).toEqual([GET_LIST, put("staging"), put("canary")]);
  },
);

test("put_echo_with_a_boolean_version_is_unknown", async () => {
  // Version 1 requested: a boolean true must never pass for it.
  const server = new Server({ puts: { canary: [{ name: "canary", version: true, release_revision: 6 }] } });
  const error = await server
    .client()
    .setLabels("refund", { version: 1, labels: ["staging", "canary", "beta"] })
    .catch((e: unknown) => e);
  expect(error).toBeInstanceOf(PartialLabelUpdateError);
  expect(error).toMatchObject({ applied: ["staging"], failedLabel: "canary", releaseRevision: 5, outcomeUnknown: true });
  expect(((error as PartialLabelUpdateError).cause as Error).constructor).toBe(ResponseValidationError);
  expect(server.calls()).toEqual([GET_LIST, put("staging"), put("canary")]);
});

test("integral_json_numbers_are_integers", async () => {
  // Literal bodies: 4.0 reaches the SDK as written and is read as the integer 4.
  const item =
    `{"id": "${SKILL_ID}", "name": "refund", "release_revision": 4.0,` +
    ' "protected_label_names": ["production"],' +
    ' "labels": [{"name": "production", "version": 2.0}, {"name": "staging", "version": 2.0}],' +
    ' "latest_version": 2.0}';
  const server = new Server({
    listing: [literal(`{"status": true, "result": {"results": [${item}], "total_pages": 1.0, "page": 1.0}}`)],
    puts: {
      staging: [literal('{"status": true, "result": {"name": "staging", "version": 3.0, "release_revision": 5.0}}')],
    },
  });
  const result = await server.client().setLabels("refund", { version: 3, labels: ["staging"] });
  const [body] = server.bodies("PUT");
  expect(body).toEqual({ version: 3, expected_release_revision: 4, expected_version: 2 });
  expect(Number.isSafeInteger(body.expected_release_revision) && Number.isSafeInteger(body.expected_version)).toBe(true);
  expect(result.releaseRevision).toBe(5);
  expect(Number.isSafeInteger(result.releaseRevision)).toBe(true);

  const pushedText =
    '{"status": true, "result": {"release_revision": 5.0, "unchanged": false,' +
    ` "version": {"number": 3.0, "digest": "${NEW_DIGEST}"},` +
    ` "skill": {"id": "${SKILL_ID}", "name": "refund"}}}`;
  const version = await new Server({ push: [literal(pushedText)] }).client().createVersion(files());
  expect([version.number, version.releaseRevision]).toEqual([3, 5]);
  expect(Number.isSafeInteger(version.number) && Number.isSafeInteger(version.releaseRevision)).toBe(true);
});

const NON_INTEGRAL: Array<[string, string]> = [
  ["fraction", '{"name": "staging", "version": 3, "release_revision": 5.5}'],
  ["unsafe", '{"name": "staging", "version": 3, "release_revision": 9007199254740992}'],
  ["version-fraction", '{"name": "staging", "version": 3.5, "release_revision": 5}'],
];

test.each(NON_INTEGRAL)("non_integral_json_numbers_fail_closed[%s]", async (_, text) => {
  const server = new Server({ puts: { staging: [literal(text)] } });
  await expect(server.client().setLabels("refund", { version: 3, labels: ["staging"] })).rejects.toThrow(
    ResponseValidationError,
  );
  expect(server.calls()).toEqual([GET_LIST, put("staging")]);
});

const EXISTING: Array<[string, Json]> = [
  ["at-latest", skill()],
  ["behind-latest", skill({ labels: { production: 1, staging: 2 } })],
  ["unassigned", skill({ labels: { staging: 2 } })],
];

test.each(EXISTING)(
  "publish_refuses_a_protected_label_on_an_existing_skill_before_pushing[%s]",
  async (_, existing) => {
    const server = new Server({ pages: [[existing]] });
    const error = await server
      .client()
      .publish("refund", files(), { labels: ["canary", "production"] })
      .catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ProtectedLabelError);
    expect(error).toMatchObject({ skillId: SKILL_ID, labels: ["production"], releaseRevision: 4, version: null });
    expect(server.calls()).toEqual([GET_LIST]);
  },
);

test("publish_refuses_a_default_protected_label_on_a_new_skill", async () => {
  const server = new Server({ pages: [[]] });
  const error = await server
    .client()
    .publish("refund", files(), { labels: ["canary", "production"] })
    .catch((e: unknown) => e);
  expect(error).toBeInstanceOf(ProtectedLabelError);
  expect(error).toMatchObject({ skillId: null, labels: ["production"], releaseRevision: null, version: null });
  expect((error as Error).message).toBe(
    `Label(s) 'production' ${PROTECTED} To start, push with create_version / createVersion (no labels), then ` +
      `request the release. ${POINTER}`,
  );
  expect(server.calls()).toEqual([GET_LIST]);
});

test("publish_refuses_a_custom_protected_label_before_pushing", async () => {
  // The existing skill protects only 'stable': the list GET is the only request.
  const server = new Server({ pages: [[skill({ protected: ["stable"] })]] });
  const error = await server
    .client()
    .publish("refund", files(), { labels: ["canary", "stable"] })
    .catch((e: unknown) => e);
  expect(error).toBeInstanceOf(ProtectedLabelError);
  expect(error).toMatchObject({ skillId: SKILL_ID, labels: ["stable"], releaseRevision: 4, version: null });
  expect(server.calls()).toEqual([GET_LIST]);
});

test("publish_moves_production_when_the_skill_does_not_protect_it", async () => {
  const server = new Server({
    pages: [[skill({ protected: ["stable"] })]],
    push: [pushed(3, { protected: ["stable"] })],
  });
  const result = await server.client().publish("refund", files(), { labels: ["canary", "production"] });
  expect(result.labels.applied).toEqual(["canary", "production"]);
  expect(server.calls()).toEqual([GET_LIST, POST_PUBLISH, put("canary"), put("production")]);
  expect(server.bodies("PUT").map((body) => body.expected_version)).toEqual([null, 2]);
});

test("publish_reads_label_pointers_from_the_push_result", async () => {
  // The pre-read has staging at 2 and no beta; the push result has staging already at the pushed version 3 (no PUT)
  // and beta at 1 (its PUT expects 1, not null).
  const server = new Server({ push: [pushed(3, { labels: { production: 2, staging: 3, beta: 1 } })] });
  const result = await server.client().publish("refund", files(), { labels: ["staging", "beta", "canary"] });
  expect(server.calls()).toEqual([GET_LIST, POST_PUBLISH, put("beta"), put("canary")]);
  const common = { version: 3, expected_digest: NEW_DIGEST };
  expect(server.bodies("PUT")).toEqual([
    { ...common, expected_release_revision: 5, expected_version: 1 },
    { ...common, expected_release_revision: 6, expected_version: null },
  ]);
  expect(result.labels.unchanged).toEqual(["staging"]);
  expect(result.labels.applied).toEqual(["beta", "canary"]);
  expect(result.labels.releaseRevision).toBe(7);
});

test("publish_on_a_new_skill_pushes_then_moves_unprotected_labels", async () => {
  const server = new Server({ pages: [[]], push: [pushed(1, { revision: 0, labels: {} })] });
  const result = await server.client().publish("refund", files(), { labels: ["staging", "canary"] });
  expect(server.calls()).toEqual([GET_LIST, POST_PUBLISH, put("staging"), put("canary")]);
  expect(server.bodies("POST")).toEqual([{ files: files(), note: "", labels: [], acknowledge_warnings: false }]);
  const common = { version: 1, expected_version: null, expected_digest: NEW_DIGEST };
  expect(server.bodies("PUT")).toEqual([
    { ...common, expected_release_revision: 0 },
    { ...common, expected_release_revision: 1 },
  ]);
  expect(result.version.number).toBe(1);
  expect(result.labels.applied).toEqual(["staging", "canary"]);
  expect(result.labels.releaseRevision).toBe(2);
});

test("publish_refuses_a_label_the_pushed_skill_protects", async () => {
  const server = new Server({
    pages: [[]],
    push: [pushed(1, { revision: 0, labels: {}, protected: ["production", "stable"] })],
  });
  const error = await server
    .client()
    .publish("refund", files(), { labels: ["stable"], tags: ["billing"] })
    .catch((e: unknown) => e);
  expect(error).toBeInstanceOf(ProtectedLabelError);
  expect(error).toMatchObject({ skillId: SKILL_ID, labels: ["stable"], releaseRevision: 0, version: 1 });
  expect((error as Error).message).toBe(
    `Label(s) 'stable' ${PROTECTED} Version 1 was created without labels; tags sent with the push were applied. ${POINTER}`,
  );
  expect(server.calls()).toEqual([GET_LIST, POST_PUBLISH]);
});

test("publish_refuses_a_protected_label_already_at_an_unchanged_push", async () => {
  // The pre-read saw no protection; the pushed skill protects production, which already points at the returned
  // version. Protection is checked before "unchanged".
  const server = new Server({
    pages: [[skill({ protected: [] })]],
    push: [pushed(2, { unchanged: true, digest: OLD_DIGEST, revision: 4 })],
  });
  const error = await server
    .client()
    .publish("refund", files(), { labels: ["production"] })
    .catch((e: unknown) => e);
  expect(error).toBeInstanceOf(ProtectedLabelError);
  expect(error).toMatchObject({ skillId: SKILL_ID, labels: ["production"], releaseRevision: 4, version: null });
  expect((error as Error).message).toBe(`Label(s) 'production' ${PROTECTED} ${POINTER}`);
  expect(server.calls()).toEqual([GET_LIST, POST_PUBLISH]);
});

const BINDS: Array<[string, unknown[][], Json, string]> = [
  [
    "other-id",
    [[skill()]],
    pushed(3, { skillId: OTHER_ID }),
    `The files were pushed to skill 'refund' (${OTHER_ID}), not 'refund'; version 3 was created and tags sent ` +
      "with the push were applied. No label was moved.",
  ],
  [
    "other-name-new",
    [[]],
    pushed(1, { revision: 0, name: "other", skillId: OTHER_ID, labels: {} }),
    `The files were pushed to skill 'other' (${OTHER_ID}), not 'refund'; version 1 was created and tags sent ` +
      "with the push were applied. No label was moved.",
  ],
  [
    "other-name",
    [[skill()]],
    pushed(3, { name: "other" }),
    `The files were pushed to skill 'other' (${SKILL_ID}), not 'refund'; version 3 was created and tags sent ` +
      "with the push were applied. No label was moved.",
  ],
  [
    "other-id-unchanged",
    [[skill()]],
    pushed(2, { skillId: OTHER_ID, unchanged: true, digest: OLD_DIGEST, revision: 4 }),
    `The files were pushed to skill 'refund' (${OTHER_ID}), not 'refund'; the push returned existing version 2 ` +
      "and tags sent with the push were applied. No label was moved.",
  ],
];

test.each(BINDS)("publish_binds_to_the_skill_the_push_hit[%s]", async (_, pages, result, message) => {
  const server = new Server({ pages, push: [result] });
  const error = await server
    .client()
    .publish("refund", files(), { labels: ["canary"] })
    .catch((e: unknown) => e);
  const pushedSkill = result.skill as Json;
  expect(error).toBeInstanceOf(SkillMismatchError);
  expect(error).toMatchObject({
    expectedName: "refund",
    skillId: pushedSkill.id,
    skillName: pushedSkill.name,
    version: (result.version as Json).number,
    unchanged: result.unchanged,
  });
  expect((error as Error).message).toBe(message);
  expect(server.calls()).toEqual([GET_LIST, POST_PUBLISH]);
});

// A returned name that is not a valid skill name is a malformed answer, and never reaches a message (a different
// valid name is a mismatch: see publish_binds_to_the_skill_the_push_hit).
const MALFORMED_PUSHED_NAME: Array<[string, string]> = [
  ["multiline-marker", `refund\n${MARKER}`],
  ["uppercase-marker", MARKER],
  ["too-long", "r".repeat(65)],
];

test.each(MALFORMED_PUSHED_NAME)("publish_refuses_a_malformed_pushed_skill_name[%s]", async (_, returned) => {
  const server = new Server({ push: [pushed(3, { name: returned })] });
  const error = await server
    .client()
    .publish("refund", files(), { labels: ["canary"] })
    .catch((e: unknown) => e);
  expect((error as Error).constructor).toBe(ResponseValidationError);
  expect((error as Error).message).toBe("push skill name is not a valid skill name");
  expect(String(error)).not.toContain(MARKER);
  expect(server.calls()).toEqual([GET_LIST, POST_PUBLISH]);
});

test("publish_moves_labels_from_the_push_result", async () => {
  const server = new Server();
  const result = await server.client().publish("refund", files(), {
    labels: ["staging", "canary"],
    expectedReleaseRevision: 4,
    expectedDigest: OLD_DIGEST,
    note: "Adds the refund steps.",
    labelNote: "ship",
    tags: ["billing"],
    evidenceRunId: EVIDENCE,
  });
  expect(server.calls()).toEqual([GET_LIST, POST_PUBLISH, put("staging"), put("canary")]);
  const [body] = server.bodies("POST");
  // Evidence goes on the label writes only, never on publish's push.
  expect(body).toEqual({
    files: files(),
    note: "Adds the refund steps.",
    labels: [],
    acknowledge_warnings: false,
    tags: ["billing"],
    expected_digest: OLD_DIGEST,
    expected_release_revision: 4,
  });
  expect(Object.keys(body)).toEqual([
    "files",
    "note",
    "labels",
    "acknowledge_warnings",
    "tags",
    "expected_digest",
    "expected_release_revision",
  ]);
  const common = { version: 3, expected_digest: NEW_DIGEST, note: "ship", evidence_run_id: EVIDENCE };
  expect(server.bodies("PUT")).toEqual([
    { ...common, expected_release_revision: 5, expected_version: 2 },
    { ...common, expected_release_revision: 6, expected_version: null },
  ]);
  expect(result.version).toEqual({
    skillId: SKILL_ID,
    name: "refund",
    number: 3,
    digest: NEW_DIGEST,
    unchanged: false,
    releaseRevision: 5,
  });
  expect(result.labels).toEqual({
    skillId: SKILL_ID,
    version: 3,
    applied: ["staging", "canary"],
    unchanged: [],
    releaseRevision: 7,
  });
});

test("publish_identical_files_leaves_a_label_already_there_unchanged", async () => {
  const server = new Server({ push: [pushed(2, { unchanged: true, digest: OLD_DIGEST, revision: 4 })] });
  const result = await server.client().publish("refund", files(), { labels: ["staging", "canary"] });
  expect(result.version.unchanged).toBe(true);
  expect(result.version.number).toBe(2);
  expect(result.labels.unchanged).toEqual(["staging"]);
  expect(result.labels.applied).toEqual(["canary"]);
  expect(server.calls()).toEqual([GET_LIST, POST_PUBLISH, put("canary")]);
  expect(server.bodies("PUT")).toEqual([
    { version: 2, expected_release_revision: 4, expected_version: null, expected_digest: OLD_DIGEST },
  ]);
});

test("publish_accepts_crlf_frontmatter_with_a_quoted_name_and_a_comment", async () => {
  const server = new Server();
  const given = [{ path: "SKILL.md", content: "---\r\nname: 'refund' # synthetic\r\ndescription: x\r\n---\r\nBody\r\n" }];
  await server.client().publish("refund", given, { labels: ["canary"] });
  expect(server.calls()).toEqual([GET_LIST, POST_PUBLISH, put("canary")]);
  expect(server.bodies("POST")[0].files).toEqual(given);
});

const WRITES: Array<[string, Call]> = [
  ["create-version", (c) => c.createVersion(files())],
  ["set-labels", (c) => c.setLabels("refund", SET)],
  ["publish", (c) => c.publish("refund", files(), { labels: ["canary"] })],
];

test.each(WRITES)("custom_source_cannot_write[%s]", async (_, call) => {
  const source: SnapshotSource = {
    resolve: async () => ({}),
    manifest: async () => ({}),
    chunk: async () => ({}),
  };
  await expect(call(new SkillsClient(source))).rejects.toThrow(TypeError);
});

test.each(WRITES)("context_credentials_cannot_write[%s]", async (_, call) => {
  const server = new Server({ auth: { type: "context", credential: "synthetic-credential" } });
  await expect(call(server.client())).rejects.toThrow(TypeError);
  expect(server.requests).toEqual([]);
});

// Python's rows are `${write}-${source}`; TypeScript has the client-default-headers source only.
const DEFAULT_IDEMPOTENCY_KEY_WRITES = WRITES.map(
  ([write, call]): [string, Call] => [`${write}-client-default-headers`, call],
);

test.each(DEFAULT_IDEMPOTENCY_KEY_WRITES)("a_default_idempotency_key_cannot_write[%s]", async (_, call) => {
  // Mixed case: a header name matches whatever its letter case.
  const server = new Server();
  server.platform.transport.config.defaultHeaders = { "IdemPotency-KEY": "synthetic-idempotency-key" };
  const error = await call(server.client()).catch((e: unknown) => e);
  expect((error as Error).constructor).toBe(TypeError);
  expect((error as Error).message).toBe(
    "A default Idempotency-Key header cannot be used with skill writes, which are sent once.",
  );
  expect(server.requests).toEqual([]);
});

test("replaced_skills_resource_leaves_the_wire_unchanged", async () => {
  const wire = (server: Server) => server.requests.map((request) => [request.method, request.url, request.body]);
  const baseline = new Server();
  const swapped = new Server();
  await baseline.client().publish("refund", files(), { labels: ["canary"] });
  const trap = new Proxy(
    {},
    {
      get() {
        throw new Error("writes must not go through client.skills");
      },
    },
  );
  Object.defineProperty(swapped.platform, "skills", { value: trap });
  await swapped.client().publish("refund", files(), { labels: ["canary"] });
  expect(wire(swapped)).toEqual(wire(baseline));
  expect(wire(swapped).map(([method]) => method)).toEqual(["GET", "POST", "PUT"]);
});

const REFUSALS: Array<[string, number, typeof APIError]> = [
  ["precondition-428", 428, APIError],
  ["forbidden-403", 403, PermissionDeniedError],
];

test.each(REFUSALS)("server_refusals_pass_through[%s]", async (_, status, cls) => {
  const server = new Server({ puts: { canary: [refusal(status)] } });
  const error = await server.client().setLabels("refund", SET).catch((e: unknown) => e);
  expect(error).toBeInstanceOf(APIError);
  expect((error as Error).constructor).toBe(cls);
  expect(error).toMatchObject({ status });
  expect(server.calls()).toEqual([GET_LIST, put("canary")]);
});

// A rejected value (a file's path or content, a label, a tag, a digest, the frontmatter) never appears in the message.
const NEVER_ECHOED: Array<[string, Call, string]> = [
  ["file-extra-key", (c) => c.createVersion(loose([{ path: "SKILL.md", content: MARKER, mode: MARKER }])), MARKER],
  ["file-path-not-str", (c) => c.createVersion(loose([{ path: [MARKER], content: MARKER }])), MARKER],
  ["file-content-not-text", (c) => c.createVersion(loose([{ path: MARKER, content: 7 }])), MARKER],
  [
    "file-path-repeated",
    (c) =>
      c.createVersion([
        { path: MARKER, content: "x" },
        { path: MARKER, content: "x" },
      ]),
    MARKER,
  ],
  [
    "file-record-as-label",
    (c) => c.setLabels("refund", { version: 3, labels: loose([{ path: "SKILL.md", content: MARKER }]) }),
    MARKER,
  ],
  ["label", (c) => c.setLabels("refund", { version: 3, labels: [MARKER] }), MARKER],
  ["tag", (c) => c.createVersion(files(), { tags: [MARKER] }), MARKER],
  ["digest", (c) => c.createVersion(files(), { expectedDigest: MARKER }), MARKER],
  [
    "frontmatter-unreadable",
    (c) => c.publish("refund", [{ path: "SKILL.md", content: `---\nname: ${MARKER}\n---\n` }], { labels: ["canary"] }),
    MARKER,
  ],
  [
    "frontmatter-other-name",
    (c) => c.publish("refund", files("synthetic-marker-7f3a"), { labels: ["canary"] }),
    "synthetic-marker-7f3a",
  ],
];

test.each(NEVER_ECHOED)("validation_errors_never_echo_the_rejected_value[%s]", async (_, call, marker) => {
  const server = new Server();
  const error = await call(server.client()).catch((e: unknown) => e);
  expect(error).toBeInstanceOf(RangeError);
  expect((error as Error).message).not.toContain(marker);
  expect(server.requests).toEqual([]);
});

// TypeScript only (Python lists have no holes): every index is checked, a hole included.

/** `items` with a hole (a missing index, not an undefined entry) at `at`. */
function holed(items: unknown[], at: number): unknown[] {
  const out = [...items];
  out.length = Math.max(out.length, at + 1);
  delete out[at];
  return out;
}

/**
 * `items` with a hole at `at` that the array's own prototype fills with `value`. The prototype is a local array made
 * for this one list; the global Array.prototype is never changed.
 */
function inherited(items: unknown[], at: number, value: unknown): unknown[] {
  const out = holed(items, at);
  const proto: unknown[] = [];
  proto[at] = value;
  Object.setPrototypeOf(out, proto);
  return out;
}

/** The default files plus an index 1 that only the list's prototype holds (a valid README.md record). */
function inheritedFiles(): unknown[] {
  return inherited([...files(), { path: "x", content: "" }], 1, { path: "README.md", content: "x" });
}

const SPARSE: Array<[string, Call]> = [
  [
    "files-create-version",
    (c) => c.createVersion(loose(holed([...files(), { path: "x", content: "" }, { path: "README.md", content: "x" }], 1))),
  ],
  ["files-publish", (c) => c.publish("refund", loose(holed(files(), 1)), { labels: ["canary"] })],
  ["labels", (c) => c.setLabels("refund", { version: 3, labels: loose(holed(["canary", "x", "beta"], 1)) })],
  ["tags", (c) => c.createVersion(files(), { tags: loose(holed(["billing", "x", "ops"], 1)) })],
  ["files-create-version-inherited", (c) => c.createVersion(loose(inheritedFiles()))],
  ["files-publish-inherited", (c) => c.publish("refund", loose(inheritedFiles()), { labels: ["canary"] })],
  [
    "labels-inherited",
    (c) => c.setLabels("refund", { version: 3, labels: loose(inherited(["canary", "x"], 1, "beta")) }),
  ],
  ["tags-inherited", (c) => c.createVersion(files(), { tags: loose(inherited(["billing", "x"], 1, "ops")) })],
];

test("holed_builds_a_real_hole", () => {
  const list = holed(["a", "b", "c"], 1);
  expect(list).toHaveLength(3);
  expect(1 in list).toBe(false);
});

test("inherited_builds_an_inherited_index", () => {
  const list = inherited(["a", "b", "c"], 1, "z");
  expect(Array.isArray(list)).toBe(true);
  expect(list).toHaveLength(3);
  expect(Object.prototype.hasOwnProperty.call(list, 1)).toBe(false);
  expect(list[1]).toBe("z");
  expect(Object.getPrototypeOf(list)).not.toBe(Array.prototype);
  expect(Object.prototype.hasOwnProperty.call(Array.prototype, 1)).toBe(false);
});

test.each(SPARSE)("sparse_arrays_are_refused[%s]", async (_, call) => {
  const server = new Server();
  await expect(call(server.client())).rejects.toThrow(RangeError);
  expect(server.requests).toEqual([]);
});

const SCOPE_CHANGED =
  "The client's base URL, credentials or workspace changed during this skill call; " +
  "it stopped before sending its next request.";

// Each change is made while a request is pending.
const SCOPE_CHANGES: Array<[string, (platform: Client) => void]> = [
  [
    "workspace",
    (platform) => {
      platform.transport.config.workspaceId = "synthetic-workspace-2";
    },
  ],
  [
    "api-key",
    (platform) => {
      platform.transport.config.auth = { type: "api_key", apiKey: "synthetic-key-2", secretKey: "synthetic-secret-2" };
    },
  ],
  [
    "http-client-workspace",
    (platform) => {
      platform.transport.config.defaultHeaders = { "X-Workspace-Id": "synthetic-workspace-2" };
    },
  ],
  [
    "base-url",
    (platform) => {
      platform.transport.config.baseUrl = "https://other.invalid";
    },
  ],
];

type ScopeStep = "list" | "push" | "put";

// The write, the request during which the client changes, and the requests sent before the call stops.
const SCOPE_STEPS: Array<[string, Call, ScopeStep, string[]]> = [
  ["publish-list", callFor("publish"), "list", [GET_LIST]],
  ["publish-push", callFor("publish"), "push", [GET_LIST, POST_PUBLISH]],
  ["set-labels-list", callFor("set_labels"), "list", [GET_LIST]],
  // The change is made while PUT 1 is pending: PUT 2 is never sent.
  [
    "set-labels-second-put",
    (c) => c.setLabels("refund", { version: 3, labels: ["staging", "canary"] }),
    "put",
    [GET_LIST, put("staging")],
  ],
];

const SCOPE_CASES = SCOPE_STEPS.flatMap(([step, call, during, expected]) =>
  SCOPE_CHANGES.map(
    ([id, change]): [string, Call, ScopeStep, string[], (platform: Client) => void] => [
      `${step}-${id}`,
      call,
      during,
      expected,
      change,
    ],
  ),
);

/** A 200 answer with `result` that makes `change` to the box's client while its request is pending. */
function okWhile(box: { server?: Server }, change: (platform: Client) => void, result: unknown): Answer {
  return new Answer(() => {
    change((box.server as Server).platform);
    return jsonResponse(200, { status: true, result });
  });
}

test.each(SCOPE_CASES)(
  "a_scope_change_mid_call_stops_before_the_next_request[%s]",
  async (_, call, during, expected, change) => {
    const box: { server?: Server } = {};
    const server =
      during === "list"
        ? new Server({ listing: [okWhile(box, change, { results: [skill()], total_pages: 1, page: 1 })] })
        : during === "push"
          ? new Server({ push: [okWhile(box, change, pushed())] })
          : new Server({ puts: { staging: [okWhile(box, change, { name: "staging", version: 3, release_revision: 5 })] } });
    box.server = server;
    // The client starts with no workspace, so a new workspace header is a change of scope.
    server.platform.transport.config.workspaceId = undefined;
    let error = await call(server.client()).catch((e: unknown) => e);
    if (during === "put") {
      // PUT 2 was provably not sent, so its outcome is known: not applied.
      expect(error).toBeInstanceOf(PartialLabelUpdateError);
      expect(error).toMatchObject({
        skillId: SKILL_ID,
        version: 3,
        applied: ["staging"],
        failedLabel: "canary",
        releaseRevision: 5,
        outcomeUnknown: false,
      });
      expect((error as Error).message).toBe(
        "Moving label 'canary' failed; labels already moved: 'staging'. Later labels were not tried.",
      );
      error = (error as PartialLabelUpdateError).cause;
    }
    expect(error).toBeInstanceOf(FutureAGIError);
    expect((error as Error).constructor).toBe(FutureAGIError);
    expect((error as Error).message).toBe(SCOPE_CHANGED);
    expect(server.calls()).toEqual(expected);
  },
);
